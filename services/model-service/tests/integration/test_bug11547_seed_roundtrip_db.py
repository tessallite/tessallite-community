"""One-model import/Save/Deploy/export acceptance and seed-adapter development checks.

The deployment gate imports one self-contained committed fixture model and
compares its exported semantic, rebinding and serving state after publication.
Source probing and asynchronous hooks sit outside this database boundary.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import bcrypt
import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import shared.model_snapshot.consistent_read as consistent_read
from shared.db.models import Dimension, Model, ModelVersion, ProjectConnection
from shared.model_snapshot.project_rehydrator import import_project
from shared.model_snapshot.project_serialiser import export_project
from src.api.personas import seed_technical_persona
from src.api.versions import CreateVersionBody, DeployBody, create_version, deploy_model
from src.auth.middleware import CurrentUser

from tests.integration.test_phase1_declarations_db import (  # noqa: F401
    _DB_URL,
    _migrated_db,
)
from tests.integration.test_demo_tenant_reset_db import isolated_database, migrate_system

pytestmark = [pytest.mark.integration]

_ROOT = Path(__file__).resolve().parents[4]
_SEED = _ROOT / "seeds" / "acme-demo" / "project.json"
_spec = importlib.util.spec_from_file_location(
    "export_acme_demo_models", _ROOT / "scripts" / "export_acme_demo_models.py"
)
export_seed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(export_seed)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="Dedicated PostgreSQL URL required")
async def test_demo_topology_bootstraps_and_repairs_admin_binding(monkeypatch):
    from scripts import reset_acme_demo_tenant, seed_acme_demo
    from shared.db import session
    from shared.db.models import LocalUser, Project, SystemTenant, UserAccessBinding
    from shared.security.persona_resolver import has_project_modeller_binding

    email = "configured-admin@example.test"
    password = "DemoAdministrator123"
    unmatched_email = "viewer@example.test"
    tenant = "acme-demo"

    monkeypatch.setenv("ACME_DEMO_EMAIL", email.upper())
    monkeypatch.setenv("ACME_DEMO_PASSWORD", password)
    monkeypatch.setenv("TESSALLITE_TEST_TENANT_RESET", "1")
    role = "acme_" + uuid.uuid4().hex
    secret = uuid.uuid4().hex
    async with isolated_database(monkeypatch) as (engine, settings):
        monkeypatch.setenv("SYSTEM_DATABASE_URL", settings.SYSTEM_DATABASE_URL)
        monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", settings.CREDENTIAL_ENCRYPTION_KEY)
        monkeypatch.setattr(reset_acme_demo_tenant, "get_settings", lambda: settings)
        async with engine.begin() as conn:
            await conn.run_sync(migrate_system)
            await conn.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{secret}'"))
        source = engine.url.set(drivername="postgresql", username=role, password=secret,
                                port=engine.url.port or 5432).render_as_string(hide_password=False)
        try:
            await reset_acme_demo_tenant._main(tenant, "Acme Demo", provision_admin=True)
            await seed_acme_demo._main("topology", tenant, source)
            async with engine.connect() as conn:
                original_id = await conn.scalar(select(SystemTenant.id))
            factory = await session.get_tenant_session_factory(tenant)
            async with factory.begin() as db:
                original_project = await db.scalar(select(Project.id))
                await db.execute(text("UPDATE local_users SET token_version = 3"))

            with monkeypatch.context() as invalid:
                invalid_password = "é" * 37 + "Demo123"
                invalid.setenv("ACME_DEMO_PASSWORD", invalid_password)
                with pytest.raises(SystemExit, match="bcrypt byte limit") as rejected:
                    await reset_acme_demo_tenant._main(tenant, "Acme Demo", provision_admin=True)
                assert invalid_password not in str(rejected.value)
            async with factory() as db:
                assert await db.scalar(select(Project.id)) == original_project
            async with engine.connect() as conn:
                assert await conn.scalar(select(SystemTenant.id)) == original_id

            await reset_acme_demo_tenant._main(tenant, "Acme Demo", provision_admin=True)
            await seed_acme_demo._main("topology", tenant, source)
            factory = await session.get_tenant_session_factory(tenant)
            async with factory.begin() as db:
                user = (await db.scalars(select(LocalUser))).one()
                assert (user.email, user.role, user.is_active, user.token_version) == (email, "tenant_admin", True, 4)
                assert bcrypt.checkpw(password.encode(), user.hashed_password.encode())
                project = (await db.scalars(select(Project))).one()
                project_id = project.id
                assert project_id != original_project
                connections = (await db.scalars(select(ProjectConnection.id))).all()
                binding = (await db.scalars(select(UserAccessBinding))).one()
                assert (binding.user_identity, binding.role, binding.project_id, binding.model_id) == (
                    email, "admin", project_id, None,
                )
                model = Model(project_id=project_id, slug="modelz", display_name="Model Z", seed="fixture", require_persona=True)
                db.add(model)
                await db.flush()
                model_id = model.id
                await db.execute(delete(UserAccessBinding).where(UserAccessBinding.id == binding.id))

            await seed_acme_demo._main("topology", tenant, source)
            await seed_acme_demo._main("topology", tenant, source)
            async with factory() as db:
                assert (await db.scalars(select(Project.id))).all() == [project_id]
                assert set((await db.scalars(select(ProjectConnection.id))).all()) == set(connections)
                assert (await db.scalars(select(UserAccessBinding.user_identity))).all() == [email]
                admin = CurrentUser(user_id=email, email=email, role="tenant_admin", tenant_id=tenant)
                viewer = CurrentUser(user_id=unmatched_email, email=unmatched_email, role="member", tenant_id=tenant)
                assert await has_project_modeller_binding(db, admin, model_id)
                assert not await has_project_modeller_binding(db, viewer, model_id)
        finally:
            await session.evict_tenant_engine(tenant)
            async with engine.begin() as conn:
                await conn.execute(text(f"DROP ROLE {role}"))


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="Dedicated PostgreSQL URL required")
async def test_import_save_deploy_export_preserves_one_model(tenant_schema_pool):
    """Bug-11547: one model survives Import, Save, Deploy and export without drift."""
    seed = json.loads(_SEED.read_text(encoding="utf-8"))
    model = next(row for row in seed["models"] if row["model"]["slug"] == "bpchar_target_proof")
    chosen_drill = [model["dimensions"][0]["id"]]
    model["model"]["default_drill_dimension_ids"] = chosen_drill
    model["model_versions"][0]["snapshot_json"]["model"]["default_drill_dimension_ids"] = chosen_drill
    connection_ids = {row["project_connection_id"]
                      for key in ("data_sources", "data_targets") for row in model[key]}
    seed.update(models=[model], included_sections=["connections"],
                connections=[row for row in seed["connections"] if row["id"] in connection_ids])
    for section in ("cross_model_recipes", "conformed_dimensions", "llm_configs",
                    "agent_config", "project_settings"):
        seed.pop(section, None)
    async with tenant_schema_pool.schema(_DB_URL) as schema:
        engine = create_async_engine(
            _DB_URL, connect_args={"server_settings": {"search_path": schema}}
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        tenant = f"roundtrip_{uuid.uuid4().hex[:8]}"
        try:
            async with factory() as db:
                imported = await import_project(copy.deepcopy(seed), db, mode="create",
                    project_slug_override=seed["project"]["slug"])
                model_ids = list(imported["id_map"]["models"].values())
                assert len(model_ids) == 1
                model_id, project_id = uuid.UUID(str(model_ids[0])), uuid.UUID(str(imported["project_id"]))
                await seed_technical_persona(db, model_id)
                await db.commit()

            async with factory() as db:
                persisted = await db.get(Model, model_id)
                imported_version = (await db.execute(
                    select(ModelVersion).where(
                        ModelVersion.model_id == model_id,
                        ModelVersion.snapshot_unavailable.is_distinct_from(True),
                    ).order_by(ModelVersion.version_number.desc()).limit(1)
                )).scalar_one()
                imported_version_id = imported_version.id
                assert persisted.deployed_version_id is None
                assert imported_version.snapshot_json["model"]["target_id"] == str(persisted.target_id)
                dimension_id = (await db.execute(
                    select(Dimension.id).where(Dimension.model_id == model_id)
                )).scalar_one()
                assert persisted.default_drill_dimension_ids == [str(dimension_id)]
                assert imported_version.snapshot_json["model"]["default_drill_dimension_ids"] == persisted.default_drill_dimension_ids

            async def tenant_db(_tenant):
                async with factory() as db:
                    yield db

            async def snapshot_factory(_tenant):
                return factory

            user = CurrentUser(user_id="roundtrip", tenant_id=tenant,
                               email="roundtrip@example.test", role="tenant_admin")
            # Only external hooks are isolated. Import, consistent Save, the
            # published pointer, snapshot validation and export remain real.
            with (
                patch("src.api.versions.get_tenant_db", tenant_db),
                patch.object(consistent_read, "get_tenant_snapshot_session_factory", snapshot_factory),
                patch("src.api.versions._validate_join_population_on_deploy", AsyncMock(return_value=[])),
                patch("src.api.versions._stale_incompatible_artifacts", AsyncMock()),
                patch("src.api.versions.audit", AsyncMock()),
                patch("src.api.versions._enqueue_pending_kpi_reeval", AsyncMock()),
                patch("src.api.versions._evict_query_router_cache", AsyncMock()),
                patch("src.api.versions.emit_webhook", AsyncMock()),
                patch("src.api.versions.trigger_predictive_cold_start", AsyncMock()),
            ):
                await deploy_model(project_id, model_id, DeployBody(),
                                   current_user=user, system_db=None)
                async with factory() as db:
                    assert (await db.get(Model, model_id)).deployed_version_id == imported_version_id
                saved = await create_version(project_id, model_id,
                    CreateVersionBody(summary="Scoped import round trip"), current_user=user)
                await deploy_model(project_id, model_id, DeployBody(version_id=saved.id),
                                   current_user=user, system_db=None)
            async with factory() as db:
                persisted = await db.get(Model, model_id)
                assert persisted.deployed_version_id == saved.id
                published = await db.get(ModelVersion, saved.id)
                assert published.snapshot_json["model"].get("target_id") == (
                    str(persisted.target_id) if persisted.target_id else None)
                assert published.snapshot_json["model"].get("default_drill_dimension_ids") == persisted.default_drill_dimension_ids
                exported = await export_project(project_id, db, tenant_slug=tenant,
                    sections=set(seed["included_sections"]), include_credentials=False)
            exported = json.loads(json.dumps(exported, default=str))
            assert len(exported["models"]) == 1
            assert export_seed.classify_drift(seed, exported) == {
                "semantic": {}, "rebinding": {}, "serving": {}}
        finally:
            await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("default_cap,stated,expected", [
    (4096, {}, 4096),
    (4096, {"bq_max_bytes_billed": 7}, 7),
    (0, {}, None),
])
async def test_project_reseed_connection_writer_seeds_only_omitted_caps(
    _migrated_db, monkeypatch, default_cap, stated, expected,
):
    """Bug-11781: preserve seed cap coverage at the delegated import boundary."""
    from scripts import seed_acme_demo_project as seed_adapter
    from shared.config.settings import get_settings

    factory, _schema = _migrated_db
    monkeypatch.setattr(get_settings(), "DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED", default_cap)
    bundle = {
        "schema_version": 1,
        "export_format": "tessallite-project/v1",
        "credentials_included": False,
        "included_sections": ["connections"],
        "project": {"slug": "seed-cap", "display_name": "Seed cap"},
        "models": [],
        "connections": [
            {"id": str(uuid.uuid4()), "display_name": "BQ", "connection_type": "bigquery", "config": dict(stated)},
            {"id": str(uuid.uuid4()), "display_name": "PG", "connection_type": "postgresql", "config": {}},
        ],
    }
    original = copy.deepcopy(bundle)
    async with factory() as db:
        result = await seed_adapter._import_bundle(db, bundle, project_slug="seed-cap")
        await db.commit()
    async with factory() as db:
        connections = (await db.execute(select(ProjectConnection).where(
            ProjectConnection.project_id == uuid.UUID(result["project_id"]),
        ))).scalars().all()
        assert len(connections) == 2
        caps = {row.connection_type: row.config.get("bq_max_bytes_billed") for row in connections}
        assert caps == {"bigquery": expected, "postgresql": None}
    assert bundle == original
