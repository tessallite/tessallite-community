"""DB-backed importer rehydration round-trip (F-020-E2).

Each ecosystem importer snapshot is rehydrated through the real
``prepare_snapshot_for_import`` + ``rehydrate_into_live`` path against a
throwaway Postgres schema, proving the importers emit ORM-aligned snapshots
that land as live rows. Skipped unless TESSALLITE_IMPORTER_REHYDRATION_DB_URL
points at a reachable Postgres.

Run:
    cd tessallite/services/model-service
    TESSALLITE_IMPORTER_REHYDRATION_DB_URL=postgresql+asyncpg://user:pw@localhost:5432/db \
      pytest tests/integration/test_importer_rehydration_harness.py -v
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager, nullcontext
from typing import AsyncIterator

import pytest
from cryptography.fernet import Fernet
from sqlglot import exp
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from shared.connector_qualify import is_date_anchor_type, registered_relation
from shared.db.model_write_lock_guard import model_write_lock_exempt
from shared.db.models import (
    AggregateDefinition,
    AggregateRefreshPolicy,
    CalendarTable,
    DataQualityRule,
    DataSource,
    Dimension,
    Join,
    KPI,
    Measure,
    Model,
    ModelColumn,
    ModelSetting,
    ModelTable,
    Persona,
    Project,
    ProjectConnection,
    UserAccessBinding,
    UserDefinedAttribute,
)
from shared.model_snapshot.credential_envelope import build_envelope
from shared.type_family import parse_scalar_type, resolve_source_scalar_type
from shared.model_snapshot.importer import prepare_snapshot_for_import
from shared.model_snapshot.rehydrator import (
    RehydrationMode,
    SnapshotSchemaError,
    rehydrate_into_live,
)
from tests.importer_rehydration_harness import (
    ImporterRehydrationCase,
    importer_rehydration_cases,
)


pytestmark = [pytest.mark.integration]


@pytest.mark.parametrize("phase", ["preview", "execute"])
@pytest.mark.parametrize("connections_present,history_available,spelling", [
    pytest.param(True, True, "canonical", id="current_connections"),
    pytest.param(True, True, "uppercase", id="uppercase_target"),
    pytest.param(True, True, "braced", id="braced_target"),
    pytest.param(False, True, "canonical", id="connections_omitted"),
    pytest.param(True, False, "canonical", id="unavailable_history"),
    pytest.param(False, False, "canonical", id="omitted_unavailable_history"),
    pytest.param(True, False, "malformed", id="malformed_history"),
    pytest.param(True, False, "malformed_fact_groups", id="malformed_fact_groups"),
    pytest.param(True, False, "malformed_levels", id="malformed_levels"),
    pytest.param(True, False, "malformed_attributes", id="malformed_attributes"),
    pytest.param(True, False, "malformed_bindings", id="malformed_bindings"),
    pytest.param(True, False, "malformed_settings_empty_list", id="malformed_settings_empty_list"),
    pytest.param(True, False, "malformed_settings_pairs", id="malformed_settings_pairs"),
    pytest.param(True, False, "malformed_settings_string", id="malformed_settings_string"),
    pytest.param(True, False, "malformed_settings_false", id="malformed_settings_false"),
    pytest.param(True, False, "malformed_settings_zero", id="malformed_settings_zero"),
    pytest.param(True, False, "malformed_settings_null", id="malformed_settings_null"),
    pytest.param(True, False, "malformed_values", id="forbidden_history_value"),
    pytest.param(True, False, "legacy", id="old_bundle_history"),
    pytest.param(True, False, "partial", id="partially_mapped_history"),
])
async def test_project_import_applies_only_usable_history_connection_mappings(
    tenant_schema_pool, monkeypatch, phase, connections_present, history_available, spelling,
):
    """Bug-13741, Bug-14208, Bug-13051; preview matches real retention."""
    from copy import deepcopy
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import ModelVersion
    from shared.model_snapshot.project_rehydrator import import_project, plan_project_import
    from shared.model_snapshot.serialiser import snapshot_model

    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} for real project import")
    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        project_id, current_target = await _seed_project(session)
        project = await session.get(Project, project_id)
        history_target, unused_target = uuid.uuid4(), uuid.uuid4()
        session.add_all([
            ProjectConnection(id=ident, project_id=project_id, display_name=label,
                              connection_type="postgresql", encrypted_credentials=b"test")
            for ident, label in ((history_target, "Historical"), (unused_target, "Unreferenced"))
        ])
        await session.commit()
        current_export, history_export, unused_export = [str(uuid.uuid4()) for _ in range(3)]
        case = next(c for c in importer_rehydration_cases() if c.name == "yaml-roundtrip")
        current = case.build_snapshot()
        current["model_settings"] = {"pocket.min_demand": 7}
        for source in current["data_sources"]:
            source["project_connection_id"] = current_export
        for column in current["columns"]:
            column["source_collation"] = "__database_default__"
        historical = deepcopy(current)
        for source in historical["data_sources"]:
            source["project_connection_id"] = history_export
        if spelling == "malformed":
            historical["dimensions"] = {}
        elif spelling == "malformed_fact_groups":
            historical["fact_groups"] = {}
        elif spelling == "malformed_levels":
            historical["hierarchies"] = [{"levels": {}}]
        elif spelling == "malformed_attributes":
            historical["hierarchies"] = [{"levels": [{"attributes": [False]}]}]
        elif spelling == "malformed_bindings":
            historical["fact_groups"] = [{"table_bindings": False}]
        elif spelling == "malformed_values":
            historical["data_sources"][0]["source_type"] = ["invalid"]
        elif spelling.startswith("malformed_settings_"):
            historical["model_settings"] = {
                "malformed_settings_empty_list": [],
                "malformed_settings_pairs": [["pocket.min_demand", 99]],
                "malformed_settings_string": "invalid",
                "malformed_settings_false": False,
                "malformed_settings_zero": 0,
                "malformed_settings_null": None,
            }[spelling]
        if spelling == "partial":
            historical["data_sources"].append(dict(
                historical["data_sources"][0], id=str(uuid.uuid4()),
                project_connection_id=str(uuid.uuid4()),
            ))
        current["model_versions"] = [{
            "id": str(uuid.uuid4()), "version_number": 1, "created_by": "fixture",
            "summary": "Historical", "snapshot_json": historical,
            "git_save_status": "success", "git_save_error": "remote_error", "git_save_attempts": 8,
            "git_deploy_status": "success", "git_deploy_error": "remote_error", "git_deploy_attempts": 9,
            "snapshot_unavailable": not history_available and not spelling.startswith("malformed") and spelling not in {"legacy", "partial"},
        }]
        bundle = {
            "schema_version": 1 if spelling == "legacy" else 2, "export_format": "tessallite-project/v1",
            "included_sections": ["connections"] if connections_present else [],
            "credentials_included": False,
            "project": {"slug": project.slug, "display_name": "Imported"}, "models": [current],
        }
        if connections_present:
            bundle["connections"] = [{"id": current_export, "display_name": "Current", "connection_type": "postgresql"}]
        history_value = str(history_target)
        if spelling == "uppercase":
            history_value = history_value.upper()
        elif spelling == "braced":
            history_value = "{" + history_value + "}"
        mapping = {current_export: str(current_target), history_export: history_value, unused_export: str(unused_target)}
        if phase == "preview":
            result = await plan_project_import(bundle, session, mode="replace", connection_mapping=mapping)
            actions = {a["export_connection_id"]: a for a in result["connection_actions"]}
            assert (history_export in actions) is history_available
            if history_available:
                assert actions[history_export]["target_connection_id"] == str(history_target)
            assert result["delete_counts"]["orphan_connections"] == (
                (1 if history_available else 2) if connections_present else 0
            )
            assert set((await session.execute(select(ProjectConnection.id))).scalars()) == {current_target, history_target, unused_target}
            assert not (await session.execute(select(Model.id))).scalars().all()
        else:
            result = await import_project(bundle, session, mode="replace", connection_mapping=mapping)
            await session.commit()
            retained = set((await session.execute(select(ProjectConnection.id))).scalars())
            assert (history_target in retained) is (history_available or not connections_present)
            version = (await session.execute(select(ModelVersion))).scalar_one()
            assert version.snapshot_unavailable is not history_available
            assert (version.git_save_status, version.git_save_error, version.git_save_attempts) == ("unknown", None, 0)
            assert (version.git_deploy_status, version.git_deploy_error, version.git_deploy_attempts) == ("unknown", None, 0)
            if spelling == "malformed_values":
                warning, = [w for w in result["warnings"] if w.code == "project_import.version_snapshot_unavailable"]
                assert "data_sources[0].source_type" in warning.detail
            assert (await session.execute(select(Model.id))).scalars().all() == [version.model_id]
            assert set((await session.execute(select(Dimension.name))).scalars()) == {
                row["name"] for row in current["dimensions"]
            }
            assert set((await session.execute(select(DataSource.project_connection_id))).scalars()) == {current_target}
            assert dict((await session.execute(select(ModelSetting.key, ModelSetting.value_json))).all()) == current["model_settings"]
            assert set((await session.scalars(select(ModelColumn.source_collation))).all()) == {"__unknown__"}
            if not history_available:
                assert version.snapshot_json == {}
                if spelling.startswith("malformed_settings_"):
                    from fastapi import HTTPException
                    from src.api import versions
                    from src.auth.middleware import CurrentUser

                    model_id, version_id = version.model_id, version.id
                    before = await snapshot_model(model_id, session, include_versions=True)
                    factory = async_sessionmaker(session.bind, expire_on_commit=False)

                    async def tenant_db(_tenant):
                        async with factory() as db:
                            yield db

                    monkeypatch.setattr(versions, "get_tenant_db", tenant_db)
                    user = CurrentUser(user_id="fixture", tenant_id="group8", email="importer@example.test",
                                       role="tenant_admin", roles=["tenant_admin"])
                    async for system_db in versions.get_system_db():
                        with pytest.raises(HTTPException) as refused:
                            await versions.revert_to_version(
                                project_id, model_id, version_id,
                                versions.RevertBody(confirm=str(version_id)),
                                current_user=user, system_db=system_db,
                            )
                    assert refused.value.status_code == 409
                    assert "Cannot revert to this version" in refused.value.detail
                    async with factory() as check:
                        after = await snapshot_model(model_id, check, include_versions=True)
                        before.pop("exported_at", None)
                        after.pop("exported_at", None)
                        assert after == before
            if history_available:
                assert {s["project_connection_id"] for s in version.snapshot_json["data_sources"]} == {str(history_target)}
                assert {c["source_collation"] for c in version.snapshot_json["columns"]} == {"__unknown__"}
                model_id = version.model_id
                await acquire_model_definition_lock(session, model_id)
                await rehydrate_into_live(model_id, version.snapshot_json, session, mode=RehydrationMode.RESTORE)
                await session.commit()
                assert set((await session.execute(select(DataSource.project_connection_id))).scalars()) == {history_target}
                # A version saved here keeps the rule discovered on this source.
                await acquire_model_definition_lock(session, model_id)
                await session.execute(update(ModelColumn).values(source_collation="__database_default__"))
                saved = await snapshot_model(model_id, session)
                await session.execute(update(ModelColumn).values(source_collation="__unknown__"))
                await rehydrate_into_live(model_id, saved, session, mode=RehydrationMode.RESTORE)
                await session.commit()
                assert set((await session.scalars(select(ModelColumn.source_collation))).all()) == {"__database_default__"}
        unused_warnings = [w for w in result["warnings"] if w.code == "project_import.connection_mapping_unused"]
        assert len(unused_warnings) == 1
        assert unused_export in unused_warnings[0].detail
        assert (history_export in unused_warnings[0].detail) is not history_available


async def test_demo_import_restores_original_and_corrected_lookup_joins(tenant_schema_pool):
    from pathlib import Path

    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import ModelVersion
    from shared.demo_seed_bundle import load_seed_bundle
    from shared.model_snapshot.project_rehydrator import import_project

    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} for real project import")
    bundle = load_seed_bundle(Path(__file__).resolve().parents[4] / "seeds/acme-demo/project.json")
    # The saved version is older than the current definition: its lookup joins are inner.
    saved = next(m for m in bundle["models"] if m["model"]["slug"] == "modell")["model_versions"][0]
    lookups = {t["id"] for t in saved["snapshot_json"]["tables"] if t["table_type"] == "dim_aggregate"}
    for join in saved["snapshot_json"]["joins"]:
        if join["left_table_id"] in lookups:
            join["join_type"] = "inner"
    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        result = await import_project(bundle, session)
        await session.commit()
        assert result["models_imported"] == 7
        model_id = (await session.execute(select(Model.id).where(Model.slug == "modell"))).scalar_one()
        versions = (await session.scalars(
            select(ModelVersion).where(ModelVersion.model_id == model_id)
            .order_by(ModelVersion.version_number)
        )).all()
        original = next(v for v in versions if v.version_number == saved["version_number"])
        assert versions[-1].version_number > original.version_number
        for version, expected in [(original, "inner"), (versions[-1], "right")]:
            assert not version.snapshot_unavailable
            await acquire_model_definition_lock(session, model_id)
            await rehydrate_into_live(model_id, version.snapshot_json, session, mode=RehydrationMode.RESTORE)
            await session.commit()
            joins = await session.scalars(
                select(Join.join_type).join(ModelTable, Join.left_table_id == ModelTable.id)
                .where(Join.model_id == model_id, ModelTable.table_type == "dim_aggregate")
            )
            assert joins.all() == [expected] * 13


@pytest.mark.parametrize("mode", ["create", "replace"])
async def test_project_json_import_refuses_invalid_pocket_settings_atomically(tenant_schema_pool, monkeypatch, mode):
    """Bug-9122: JSON refusal leaves neither a new copy nor a partial replacement."""
    import httpx
    from unittest.mock import AsyncMock
    from src.api import project_import_export as api
    from src.auth.middleware import CurrentUser
    from src.main import app

    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} to run DB-backed importer rehydration tests")
    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        project_id, _ = await _seed_project(session)
        original_model_id = uuid.uuid4()
        project = await session.get(Project, project_id)
        slug = project.slug if mode == "replace" else "invalid_pocket_copy"
        session.add(Model(id=original_model_id, project_id=project_id, slug="original", display_name="Original", seed="fixture"))
        await session.commit()
        factory = async_sessionmaker(session.bind, expire_on_commit=False)
        async def tenant_db(_tenant):
            async with factory() as db:
                yield db
        monkeypatch.setattr(api, "get_tenant_db", tenant_db)
        # Licence budgeting is outside this import validation/transaction boundary.
        monkeypatch.setattr(api, "enforce_import_model_cap", AsyncMock())
        user = CurrentUser(user_id="fixture", tenant_id="group8", email="importer@example.test", role="tenant_admin", roles=["tenant_admin"])
        app.dependency_overrides[api.require_tenant_admin] = lambda: user
        app.dependency_overrides[api.forbid_embed_user] = lambda: user
        invalid = {"ttl_days": 0} if mode == "create" else {"refresh_policy": {"is_enabled": True, "cron_expression": None}}
        bundle = {"schema_version": 2, "export_format": "tessallite-project/v1", "included_sections": [],
                  "project": {"slug": slug, "display_name": "Copy"}, "models": [{
                      "schema_version": 14, "model": {"id": str(uuid.uuid4()), "slug": "copy", "display_name": "Copy"},
                      "pockets": [{"id": str(uuid.uuid4()), "physical_table_name": "pocket_invalid", **invalid}],
                  }]}
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post("/api/v1/projects/import", json={"bundle": bundle, "mode": mode})
            assert response.status_code == 422, response.text
            assert "pocket_invalid" in response.json()["detail"]
            assert ("ttl_days" if mode == "create" else "cron_expression") in response.json()["detail"]
        finally:
            app.dependency_overrides.pop(api.require_tenant_admin, None)
            app.dependency_overrides.pop(api.forbid_embed_user, None)
        async with factory() as check:
            assert (await check.execute(select(Project.id))).scalars().all() == [project_id]
            assert (await check.execute(select(Model.id))).scalars().all() == [original_model_id]

DB_URL_ENV = "TESSALLITE_IMPORTER_REHYDRATION_DB_URL"


def _db_url() -> str | None:
    """This file's own setting, else the database the neighbouring integration
    files use, which the test job provides. With only its own setting the file
    was skipped in every run."""
    return os.environ.get(DB_URL_ENV) or os.environ.get("TESSALLITE_VERSIONING_DB_URL")


@asynccontextmanager
async def _isolated_schema_session(db_url: str, pool) -> AsyncIterator[AsyncSession]:
    async with pool.schema(db_url) as schema:
        engine = create_async_engine(
            db_url, connect_args={"server_settings": {"search_path": schema}},
        )
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                session.info["tenant_id"] = "group8"
                yield session
        finally:
            await engine.dispose()


@asynccontextmanager
async def _fresh_source_schema(db_url: str) -> AsyncIterator[str]:
    """A source schema of its own: the reusable product schema refuses added tables."""
    schema = f"import_source_{uuid.uuid4().hex}"
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        try:
            yield schema
        finally:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    finally:
        await engine.dispose()


async def _seed_project(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    project_id = uuid.uuid4()
    connection_id = uuid.uuid4()
    session.add(
        Project(
            id=project_id,
            slug=f"importer-harness-{project_id.hex[:8]}",
            display_name="Importer Harness",
        )
    )
    session.add(
        ProjectConnection(
            id=connection_id,
            project_id=project_id,
            display_name="Harness Source",
            connection_type="postgresql",
            encrypted_credentials=b"test",
            config={},
        )
    )
    await session.flush()
    return project_id, connection_id


async def _rehydrate_case(
    session: AsyncSession,
    case: ImporterRehydrationCase,
    project_id: uuid.UUID,
    connection_id: uuid.UUID,
    *,
    source_schema: str | None = None,
) -> uuid.UUID:
    snapshot = case.build_snapshot()
    if source_schema is not None:
        for table in snapshot["tables"]:
            leaf = table["physical_name"].rsplit(".", 1)[-1]
            table["physical_name"] = f"{source_schema}.{leaf}"
    if case.inject_project_connection:
        for source in snapshot.get("data_sources", []) or []:
            source.setdefault("project_connection_id", str(connection_id))

    new_model_id = uuid.uuid4()
    rewritten, _missing = prepare_snapshot_for_import(
        snapshot,
        new_model_id=new_model_id,
    )
    slug = rewritten.get("model", {}).get("slug") or case.name
    session.add(
        Model(
            id=new_model_id,
            project_id=project_id,
            slug=slug,
            display_name=rewritten.get("model", {}).get("display_name") or slug,
            seed=str(uuid.uuid4()),
        )
    )
    await session.flush()

    await rehydrate_into_live(
        new_model_id,
        rewritten,
        session,
        actor="importer-rehydration-harness",
        force_aggregate_pending=True,
        force_pocket_stale=True,
    )
    await session.flush()
    return new_model_id


async def _count(session: AsyncSession, model_cls, *criteria) -> int:
    result = await session.execute(
        select(func.count()).select_from(model_cls).where(*criteria)
    )
    return int(result.scalar_one())


async def test_bug_8702_pre_0194_bundle_persists_declared_join_orientation(tenant_schema_pool):
    """A legacy-shaped bundle lands as the same declaration repaired by 0194.

    This runs the production import rewrite and rehydrator against PostgreSQL,
    then reads the actual live join row.  A raw ``many_to_one`` orientation
    would make pocket population proof refuse the imported edge indefinitely.
    """
    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} to run DB-backed importer rehydration tests")

    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        project_id, connection_id = await _seed_project(session)
        case = next(
            item for item in importer_rehydration_cases()
            if item.name == "yaml-roundtrip"
        )
        snapshot = case.build_snapshot()
        source_connection_id = str(uuid.uuid4())
        snapshot["data_sources"][0]["project_connection_id"] = source_connection_id
        legacy_join = snapshot["joins"][0]
        legacy_join["join_type"] = "many_to_one"
        # Hand-edited bundles bypass the API enum. Migration 0194 treats an
        # invalid non-null cardinality as unresolved and recovers fan-out from
        # the legacy join token; the post-migration import boundary must match.
        legacy_join["cardinality"] = "not_a_cardinality"

        new_model_id = uuid.uuid4()
        rewritten, missing = prepare_snapshot_for_import(
            snapshot,
            new_model_id=new_model_id,
            connection_mapping={source_connection_id: str(connection_id)},
        )
        assert missing == []
        session.add(
            Model(
                id=new_model_id,
                project_id=project_id,
                slug=rewritten["model"]["slug"],
                display_name=rewritten["model"]["display_name"],
                seed=str(uuid.uuid4()),
            )
        )
        await session.flush()

        await rehydrate_into_live(
            new_model_id,
            rewritten,
            session,
            actor="bug-8702-import-test",
            preserve_destination_seed=True,
        )
        await session.commit()

        result = await session.execute(
            select(Join.join_type, Join.cardinality).where(
                Join.model_id == new_model_id
            )
        )
        assert result.one() == ("left", "many_to_one")


_OMITTED = object()


def _snapshot_with_refresh_policy(raw_value: object = _OMITTED) -> tuple[dict, str, str]:
    """Build an importer-shaped snapshot carrying one refresh-policy value.

    The YAML importer supplies the normal model graph; this adds the target and
    aggregate rows needed to reach the policy INSERT in the real rehydrator.
    ``raw_value`` deliberately stays untyped so this exercises the JSON bundle
    boundary rather than a Pydantic model.
    """
    yaml_case = next(
        case for case in importer_rehydration_cases() if case.name == "yaml-roundtrip"
    )
    snapshot = yaml_case.build_snapshot()
    model_id = snapshot["model"]["id"]
    connection_id = str(uuid.uuid4())
    snapshot["data_sources"][0]["project_connection_id"] = connection_id

    target_id = str(uuid.uuid4())
    snapshot["data_targets"] = [
        {
            "id": target_id,
            "model_id": model_id,
            "project_connection_id": connection_id,
            "target_type": "postgresql",
            "display_name": "Import Harness Target",
            "config": {},
        }
    ]
    aggregate_id = str(uuid.uuid4())
    policy = {
        "id": str(uuid.uuid4()),
        "aggregate_definition_id": aggregate_id,
        "refresh_mode": "incremental",
        "cron_expression": "0 2 * * *",
        "incremental_column": "business_date",
        "incremental_lookback": 7,
        "is_enabled": True,
    }
    if raw_value is not _OMITTED:
        policy["incremental_append_only"] = raw_value
    snapshot["aggregates"] = [
        {
            "id": aggregate_id,
            "model_id": model_id,
            "target_id": target_id,
            "physical_table_name": "agg_source_seed_policy",
            "target_schema": "public",
            "status": "active",
            "grain": [],
            "columns": [],
            "refresh_policy": policy,
        }
    ]
    return snapshot, connection_id, aggregate_id


@pytest.mark.parametrize("has_obsolete_scope", [False, True])
async def test_import_keeps_personas_separate_from_aggregates(tenant_schema_pool, has_obsolete_scope):
    """Preserve persona permissions; an older bundle's aggregate persona scope imports as a model aggregate."""
    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} to run DB-backed importer rehydration tests")

    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        project_id, connection_id = await _seed_project(session)
        snapshot, source_connection_id, source_aggregate_id = _snapshot_with_refresh_policy(False)
        group_id = str(uuid.uuid4())
        fact = next(table for table in snapshot["tables"] if table["table_type"] == "fact")
        snapshot["fact_groups"] = [{
            "id": group_id, "model_id": snapshot["model"]["id"],
            "name": "Import Population", "slug": "import_population",
            "table_bindings": [{
                "id": str(uuid.uuid4()), "fact_group_id": group_id,
                "model_table_id": fact["id"],
            }],
        }]
        source_persona_id = str(uuid.uuid4())
        snapshot["personas"] = [{
            "id": source_persona_id,
            "model_id": snapshot["model"]["id"],
            "name": "Import Audience",
            "slug": "import_audience",
            "audience_roles": ["admin"],
            "included_measure_ids": [snapshot["measures"][0]["id"]],
        }]
        snapshot["aggregates"][0]["persona_id"] = source_persona_id if has_obsolete_scope else None
        new_model_id = uuid.uuid4()
        rewritten, missing = prepare_snapshot_for_import(
            snapshot,
            new_model_id=new_model_id,
            connection_mapping={source_connection_id: str(connection_id)},
        )
        assert missing == []
        session.add(Model(
            id=new_model_id, project_id=project_id,
            slug=rewritten["model"]["slug"],
            display_name=rewritten["model"]["display_name"],
            seed=str(uuid.uuid4()),
        ))
        await session.flush()
        async with model_write_lock_exempt(session, "test: import into newly created model"):
            assert await rehydrate_into_live(
                new_model_id, rewritten, session,
                force_aggregate_pending=True, force_pocket_stale=True,
                preserve_destination_seed=True,
            ) == []
        await session.commit()

        aggregate = (await session.execute(select(AggregateDefinition).where(
            AggregateDefinition.model_id == new_model_id,
        ))).scalar_one()
        persona = (await session.execute(select(Persona).where(
            Persona.model_id == new_model_id,
        ))).scalar_one()
        assert str(aggregate.id) != source_aggregate_id
        assert str(persona.id) != source_persona_id
        assert persona.included_measure_ids == [rewritten["measures"][0]["id"]]
        assert aggregate.status == "pending"
        assert aggregate.physical_table_name != snapshot["aggregates"][0]["physical_table_name"]
        assert aggregate.built_for_version_id is None
        assert aggregate.built_for_epoch is None


@pytest.mark.parametrize(
    ("raw_value", "valid", "expected"),
    [
        pytest.param(1, False, None, id="numeric-one-rejected"),
        pytest.param(0, False, None, id="numeric-zero-rejected"),
        pytest.param("true", False, None, id="string-true-rejected"),
        pytest.param("false", False, None, id="string-false-rejected"),
        pytest.param(None, False, None, id="explicit-null-rejected"),
        pytest.param(_OMITTED, True, False, id="omitted-legacy-false"),
        pytest.param(False, True, False, id="canonical-false"),
        # Bug-8768 (Adjustment 4): on IMPORT (force_aggregate_pending=True) even a
        # canonical-true declaration is RESET to false — the append-only assertion
        # is about one specific source and the imported model may point at data
        # that behaves differently. It validates strictly (a non-bool still
        # raises) and is then disabled pending review.
        pytest.param(True, True, False, id="canonical-true-reset-on-import"),
    ],
)
async def test_snapshot_import_rehydrates_strict_append_only_boolean(
    tenant_schema_pool,
    raw_value: object,
    valid: bool,
    expected: bool | None,
):
    """Bug-8768: the real import path must not coerce JSON values to Boolean, and
    (Adjustment 4) must reset an imported append-only declaration to false.

    This uses the same prepare/rekey + rehydrate sequence as the model-service
    import endpoints and a real PostgreSQL schema. Invalid values must fail
    before the policy INSERT; omitted legacy snapshots retain a durable False;
    and a valid true value validates strictly then lands as false because import
    (force_aggregate_pending=True) disables incremental pending review.
    """
    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} to run DB-backed importer rehydration tests")

    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        project_id, connection_id = await _seed_project(session)
        snapshot, source_connection_id, _ = _snapshot_with_refresh_policy(raw_value)
        new_model_id = uuid.uuid4()
        rewritten, missing = prepare_snapshot_for_import(
            snapshot,
            new_model_id=new_model_id,
            connection_mapping={source_connection_id: str(connection_id)},
        )
        assert missing == []
        session.add(
            Model(
                id=new_model_id,
                project_id=project_id,
                slug=rewritten["model"]["slug"],
                display_name=rewritten["model"]["display_name"],
                seed=str(uuid.uuid4()),
            )
        )
        await session.flush()
        aggregate_id = uuid.UUID(rewritten["aggregates"][0]["id"])

        if not valid:
            with pytest.raises(
                SnapshotSchemaError,
                match=r"aggregates\[0\]\.refresh_policy\.incremental_append_only:",
            ):
                await rehydrate_into_live(
                    new_model_id,
                    rewritten,
                    session,
                    actor="bug-8768-import-test",
                    force_aggregate_pending=True,
                    force_pocket_stale=True,
                    preserve_destination_seed=True,
                )
            await session.rollback()
            assert await _count(
                session,
                AggregateRefreshPolicy,
                AggregateRefreshPolicy.aggregate_definition_id == aggregate_id,
            ) == 0
            return

        await rehydrate_into_live(
            new_model_id,
            rewritten,
            session,
            actor="bug-8768-import-test",
            force_aggregate_pending=True,
            force_pocket_stale=True,
            preserve_destination_seed=True,
        )
        await session.commit()
        result = await session.execute(
            select(AggregateRefreshPolicy.incremental_append_only).where(
                AggregateRefreshPolicy.aggregate_definition_id == aggregate_id
            )
        )
        assert result.scalar_one() is expected


async def _import_append_only_and_read_back(session, *, mode, force_pending):
    """Rehydrate an append-only=true policy and return its persisted value."""
    project_id, connection_id = await _seed_project(session)
    snapshot, source_connection_id, _ = _snapshot_with_refresh_policy(True)
    new_model_id = uuid.uuid4()
    rewritten, missing = prepare_snapshot_for_import(
        snapshot,
        new_model_id=new_model_id,
        connection_mapping={source_connection_id: str(connection_id)},
    )
    assert missing == []
    session.add(
        Model(
            id=new_model_id,
            project_id=project_id,
            slug=rewritten["model"]["slug"],
            display_name=rewritten["model"]["display_name"],
            seed=str(uuid.uuid4()),
        )
    )
    await session.flush()
    aggregate_id = uuid.UUID(rewritten["aggregates"][0]["id"])
    kwargs = {"actor": "bug-8768-r105-test"}
    if mode is not None:
        kwargs["mode"] = mode
    if force_pending:
        kwargs["force_aggregate_pending"] = True
        kwargs["force_pocket_stale"] = True
        kwargs["preserve_destination_seed"] = True
    await rehydrate_into_live(new_model_id, rewritten, session, **kwargs)
    await session.commit()
    return (
        await session.execute(
            select(AggregateRefreshPolicy.incremental_append_only).where(
                AggregateRefreshPolicy.aggregate_definition_id == aggregate_id
            )
        )
    ).scalar_one()


async def test_default_import_mode_resets_append_only_without_force_pending(tenant_schema_pool):
    """B8768-R1-05 root cause: the append-only reset is keyed on the rehydration
    MODE (default IMPORT), NOT on ``force_aggregate_pending``. The demo re-seed
    importer omitted the physical-rebind flag, and the OLD code only reset when
    that flag was set — so a true declaration transferred onto a new source.
    With the reset decoupled, a default (import) rehydration resets it even with
    no force-pending flag. Fails before the fix (reset was gated on force_pending)."""
    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} to run DB-backed importer rehydration tests")
    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        persisted = await _import_append_only_and_read_back(
            session, mode=None, force_pending=False
        )
    assert persisted is False


async def test_restore_mode_preserves_append_only(tenant_schema_pool):
    """B8768-R1-05: the single RESTORE caller (version restore, same source)
    preserves a valid append-only declaration."""
    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} to run DB-backed importer rehydration tests")
    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        persisted = await _import_append_only_and_read_back(
            session, mode=RehydrationMode.RESTORE, force_pending=False
        )
    assert persisted is True


async def _seed_neighbour_model(
    session: AsyncSession, project_id: uuid.UUID, connection_id: uuid.UUID
) -> dict[str, uuid.UUID]:
    """Seed a SECOND model in the same tenant schema and return its row ids.

    This is what makes the cross-model test faithful rather than a constraint
    test. The ids a hand-edited bundle carries are REAL rows that exist in the
    tenant schema and belong to somebody else — every database FK is satisfied,
    so the FK constraint catches nothing and only the rehydrator's membership
    guard stands between the import and a cross-model binding. Pointing at a
    fabricated id would merely prove Postgres enforces its own constraints.
    """
    model = Model(
        id=uuid.uuid4(), project_id=project_id, slug="neighbour-model",
        display_name="Neighbour", seed=str(uuid.uuid4()),
    )
    session.add(model)
    await session.flush()
    source = DataSource(
        id=uuid.uuid4(), model_id=model.id,
        project_connection_id=connection_id, source_type="jdbc",
        display_name="Neighbour Source", config={},
    )
    session.add(source)
    await session.flush()
    calendar = CalendarTable(
        id=uuid.uuid4(), data_source_id=source.id,
        table_name="neighbour_calendar", dialect="postgresql",
    )
    table = ModelTable(
        id=uuid.uuid4(), model_id=model.id, source_id=source.id,
        table_type="fact", physical_name="neighbour_fact",
        alias="neighbour_fact", display_name="Neighbour Fact",
    )
    session.add_all([calendar, table])
    await session.flush()
    column = ModelColumn(
        id=uuid.uuid4(), model_table_id=table.id, column_name="secret_amount",
        data_type="numeric",
    )
    measure = Measure(
        id=uuid.uuid4(), model_id=model.id, name="neighbour_revenue",
    )
    dimension = Dimension(
        id=uuid.uuid4(), model_id=model.id, name="neighbour_date",
        is_time_dim=True,
    )
    session.add_all([column, measure, dimension])
    await session.flush()
    return {
        "model_id": model.id, "calendar_id": calendar.id,
        "column_id": column.id, "measure_id": measure.id,
        "dimension_id": dimension.id,
    }


async def test_bug8950_import_refuses_every_cross_model_fk_without_mutation(tenant_schema_pool):
    """Bug-8932/8950/12980: refuse foreign calendar, quality and KPI references.

    Group 2's contract rejects the definition instead of silently clearing or
    dropping it. Check each carrier independently against real neighbouring
    PostgreSQL rows, so one invalid field cannot mask another missing guard.
    """
    from copy import deepcopy

    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} to run DB-backed importer rehydration tests")

    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        project_id, connection_id = await _seed_project(session)
        foreign = await _seed_neighbour_model(session, project_id, connection_id)
        await session.commit()

        case = next(
            item for item in importer_rehydration_cases()
            if item.name == "yaml-roundtrip"
        )
        snapshot = case.build_snapshot()
        source_connection_id = str(uuid.uuid4())
        snapshot["data_sources"][0]["project_connection_id"] = source_connection_id

        # The bundle declares no calendar of its own, yet binds a table to one.
        snapshot["calendar_tables"] = []
        snapshot["tables"][0]["calendar_table_id"] = str(foreign["calendar_id"])
        snapshot["data_quality_rules"] = [
            {
                "id": str(uuid.uuid4()),
                "name": "foreign_target_rule",
                "target_type": "column",
                "target_id": str(foreign["column_id"]),
                "rule_type": "not_null",
                "severity": "error",
                "is_enabled": True,
            }
        ]
        snapshot["kpis"] = [
            {
                "id": str(uuid.uuid4()),
                "name": "foreign_fk_kpi",
                "time_dimension_id": str(foreign["dimension_id"]),
                "value_measure_id": str(foreign["measure_id"]),
                "goal_measure_id": str(foreign["measure_id"]),
                "target_measure_id": str(foreign["measure_id"]),
            }
        ]

        new_model_id = uuid.uuid4()
        rewritten, missing = prepare_snapshot_for_import(
            snapshot,
            new_model_id=new_model_id,
            connection_mapping={source_connection_id: str(connection_id)},
        )
        assert missing == []
        # The re-key must not have quietly rewritten the foreign ids into
        # in-model ones; that would make the assertions below vacuous.
        assert rewritten["tables"][0]["calendar_table_id"] == str(
            foreign["calendar_id"]
        )
        assert rewritten["data_quality_rules"][0]["target_id"] == str(
            foreign["column_id"]
        )
        assert rewritten["kpis"][0]["value_measure_id"] == str(
            foreign["measure_id"]
        )

        session.add(
            Model(
                id=new_model_id,
                project_id=project_id,
                slug=rewritten["model"]["slug"],
                display_name=rewritten["model"]["display_name"],
                seed=str(uuid.uuid4()),
            )
        )
        await session.flush()

        clean = deepcopy(rewritten)
        clean["tables"][0]["calendar_table_id"] = None
        clean["data_quality_rules"] = []
        clean["kpis"] = []
        cases = [("tables[0].calendar_table_id", "calendar"),
                 ("data_quality_rules[0].target_id", "quality")]
        cases.extend((f"kpis[0].{key}", key) for key in (
            "time_dimension_id", "value_measure_id", "goal_measure_id", "target_measure_id",
        ))
        for field, carrier in cases:
            candidate = deepcopy(clean)
            if carrier == "calendar":
                candidate["tables"][0]["calendar_table_id"] = str(foreign["calendar_id"])
            elif carrier == "quality":
                candidate["data_quality_rules"] = deepcopy(rewritten["data_quality_rules"])
            else:
                row = deepcopy(rewritten["kpis"][0])
                for key in ("time_dimension_id", "value_measure_id", "goal_measure_id", "target_measure_id"):
                    row[key] = rewritten["kpis"][0][key] if key == carrier else None
                candidate["kpis"] = [row]
            with pytest.raises(SnapshotSchemaError) as refusal:
                await rehydrate_into_live(
                    new_model_id, candidate, session,
                    actor="bug-8950-cross-model-fk-test", preserve_destination_seed=True,
                )
            assert field in str(refusal.value), carrier
            assert await _count(session, ModelTable, ModelTable.model_id == new_model_id) == 0
            assert await _count(session, DataQualityRule, DataQualityRule.model_id == new_model_id) == 0
            assert await _count(session, KPI, KPI.model_id == new_model_id) == 0
        await session.rollback()
        assert await session.get(Model, new_model_id) is None
        assert await _count(session, Measure, Measure.id == foreign["measure_id"]) == 1
        assert await _count(session, CalendarTable, CalendarTable.id == foreign["calendar_id"]) == 1


@pytest.mark.parametrize(
    "case",
    importer_rehydration_cases(),
    ids=lambda case: case.name,
)
async def test_importer_snapshot_rehydrates_against_postgres(
    tenant_schema_pool,
    case: ImporterRehydrationCase,
    monkeypatch,
):
    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} to run DB-backed importer rehydration tests")

    expected_filtered = {
        "cube-with-join": {
            "completed_amount": 20,
            "completed_orders": 2,
            "completed_customers": 1,
            "completed_comments": 1,
        },
        "dbt": {"completed_total": 20, "completed_customers": 1},
    }.get(case.name)
    source = _fresh_source_schema(db_url) if expected_filtered else nullcontext()
    async with source as source_schema, _isolated_schema_session(db_url, tenant_schema_pool) as session:
        project_id, connection_id = await _seed_project(session)

        if case.name == "catalog":
            # The endpoint binds a catalogue import to its own placeholder connection.
            (await session.get(ProjectConnection, connection_id)).config = {
                "unconfigured": True, "import_placeholder": True,
            }
            await session.flush()
        model_id = await _rehydrate_case(
            session,
            case,
            project_id,
            connection_id,
            source_schema=source_schema,
        )

        assert await _count(session, DataSource, DataSource.model_id == model_id) >= 1
        assert await _count(session, ModelTable, ModelTable.model_id == model_id) >= 1

        table_ids = select(ModelTable.id).where(ModelTable.model_id == model_id)
        assert await _count(
            session,
            ModelColumn,
            ModelColumn.model_table_id.in_(table_ids),
        ) >= 1
        assert (
            await _count(session, Dimension, Dimension.model_id == model_id)
            + await _count(session, Measure, Measure.model_id == model_id)
        ) >= 1

        if expected_filtered:
            await _prove_filtered_imports(
                monkeypatch, session, db_url, project_id, model_id, connection_id, expected_filtered,
            )

        if case.name == "catalog":
            rows = (await session.execute(
                select(ModelTable.physical_name, ModelTable.alias, ModelColumn.column_name,
                       ModelColumn.data_type, Dimension.is_time_dim)
                .join(ModelColumn, ModelColumn.model_table_id == ModelTable.id)
                .join(Dimension, Dimension.source_column_id == ModelColumn.id)
                .where(ModelTable.model_id == model_id)
            )).all()
            orders = {"sales.orders", "finance.orders", "sales_eu.public.orders", "sales_us.public.orders"}
            assert {row.physical_name for row in rows} == orders | {"events"}
            assert len({row.alias for row in rows}) == 5
            assert {registered_relation(r.physical_name).catalog for r in rows
                    if r.physical_name.endswith(".public.orders")} == {"sales_eu", "sales_us"}
            for name in orders:
                assert {
                    r.column_name: (r.data_type, r.is_time_dim) for r in rows if r.physical_name == name
                } == {
                    "ordered": ("date", True),
                    "amount": ("NUMERIC", False),
                    "received_at": ("timestamp with time zone", True),
                    "sent_at": ("TIMESTAMPTZ", True),
                    "recorded_at": ("timestamp(6) without time zone", True),
                    "opening_time": ("TIME", False),
                }
            assert all(is_date_anchor_type(r.data_type) == r.is_time_dim for r in rows)
            assert {
                r.column_name: (r.data_type, r.is_time_dim) for r in rows if r.physical_name == "events"
            } == {
                "order_date": ("date", True),
                "recorded_at": ("timestamp without time zone", True),
                "received_at": ("timestamp with time zone", True),
                "opening_time": ("time", False),
                "registered_at": ("smalldatetime", True),
                "stamp": ("timestamp", True),
                "revision": ("rowversion", False),
                "elapsed": ("string", False),
                "location": ("string", False),
            }
            registered = next(r.data_type for r in rows if r.column_name == "registered_at")
            assert parse_scalar_type(resolve_source_scalar_type(registered, "sqlserver")).this == exp.DType.TIMESTAMP
            assert await _count(session, Measure, Measure.model_id == model_id) == 0

            await _check_catalog_binding(session, project_id, model_id, connection_id, monkeypatch)

        if case.name == "atscale":
            measure = (await session.scalars(select(Measure).where(
                Measure.model_id == model_id, Measure.name == "net_amount",
            ))).one()
            assert measure.source_column_id is None
            attribute = await session.get(UserDefinedAttribute, measure.user_defined_attribute_id)
            assert attribute is not None and attribute.model_id == model_id

        if case.name == "yaml-roundtrip":
            column_types = dict((await session.execute(
                select(ModelColumn.column_name, ModelColumn.data_type)
                .where(ModelColumn.model_table_id.in_(table_ids))
                .distinct()
            )).all())
            assert column_types == {
                "customer_id": "bigint", "customer_name": "character varying", "amount": "numeric(18,2)",
            }

        imported_measures = {
            "cube-with-join": ("cumulative_amount", "total_amount"),
            "atscale": ("amount_stddev", "total_amount"),
            "dbt": ("count_true", "order_total"),
        }.get(case.name)
        if imported_measures:
            unsupported, supported = imported_measures
            from shared.db.model_lock import acquire_model_definition_lock
            from shared.semantic.model_validator import revalidate_model

            measures = {measure.name: measure for measure in (await session.scalars(
                select(Measure).where(Measure.model_id == model_id)
            ))}
            assert measures[unsupported].source_column_id is not None
            await acquire_model_definition_lock(session, model_id)
            await revalidate_model(model_id, session)
            await session.commit()
            await session.refresh(measures[unsupported])
            assert measures[unsupported].is_invalid
            assert "imported as a disabled measure" in measures[unsupported].invalid_reason.casefold()
            assert not measures[supported].is_invalid


async def _check_catalog_binding(session, project_id, model_id, postgres_id, monkeypatch):
    from unittest.mock import AsyncMock

    from shared.db.model_lock import acquire_model_definition_lock
    from shared.schemas.pydantic_models import DataSourceUpdate
    from src.api import dimensions, hierarchies, sources, table_attributes, tables
    from src.auth.middleware import CurrentUser
    from src.api._default_date_dimension import classify_candidates

    source_id = await session.scalar(select(DataSource.id).where(DataSource.model_id == model_id))
    await acquire_model_definition_lock(session, model_id)
    stamp = await session.scalar(select(ModelColumn.id).join(ModelTable, ModelTable.id == ModelColumn.model_table_id).where(
        ModelTable.model_id == model_id, ModelColumn.column_name == "stamp",
    ))
    manual = Dimension(model_id=model_id, name="manual_stamp", source_column_id=stamp, is_time_dim=False)
    session.add(manual)
    sqlserver_id = uuid.uuid4()
    session.add(ProjectConnection(
        id=sqlserver_id, project_id=project_id, display_name="Versioned source",
        connection_type="sqlserver", encrypted_credentials=b"test", config={},
    ))
    await session.commit()
    sessions = async_sessionmaker(session.bind, expire_on_commit=False, info={"tenant_id": "group8"})

    async def tenant_db(_tenant):
        async with sessions() as db:
            yield db

    for module in (sources, tables, table_attributes, dimensions):
        monkeypatch.setattr(module, "get_tenant_db", tenant_db)
    monkeypatch.setattr(sources, "enforce_demo_source_locked", AsyncMock())
    user = CurrentUser(user_id="fixture", tenant_id="group8", email="importer@example.test",
                       role="tenant_admin", roles=["tenant_admin"])
    for connection_id, temporal in ((sqlserver_id, False), (postgres_id, True)):
        await sources.update_source(
            project_id, model_id, source_id, DataSourceUpdate(project_connection_id=connection_id, config={"schema": "public"}), user,
        )
        expected = {"stamp": temporal, "revision": False, "registered_at": True}
        async with sessions() as db:
            assert not (await db.get(Dimension, manual.id)).is_time_dim
            columns = (await db.execute(
                select(ModelColumn, Dimension.is_time_dim)
                .join(Dimension, Dimension.source_column_id == ModelColumn.id)
                .where(Dimension.model_id == model_id, Dimension.id != manual.id, ModelColumn.column_name.in_(expected))
            )).all()
            assert {col.column_name: flag for col, flag in columns} == expected
            assert {col.column_name: col.data_type for col, _ in columns} == {
                "stamp": "timestamp", "revision": "rowversion", "registered_at": "smalldatetime",
            }
            choices = await classify_candidates(db, model_id, measure_table=None)
            eligible = {c.column_id for c in choices if c.eligible}
            unassigned = {c.id for c in await hierarchies._get_unassigned_date_cols(db, model_id)}
            for col, flag in columns:
                assert (col.id in eligible) == (col.id in unassigned) == flag
                attribute = await hierarchies._resolve_attribute(
                    db, project_id=project_id, model_id=model_id, attribute_id=col.id, source="physical_column",
                )
                assert is_date_anchor_type(attribute.ref.data_type) == flag
        batch = await tables.list_tables_with_attributes(project_id, model_id, user)
        assert {attr.name: is_date_anchor_type(attr.data_type) for table in batch
                for attr in table.attributes if attr.name in expected} == expected
        event_table = next(row.table.id for row in batch if row.table.physical_name == "events")
        attrs = await table_attributes.list_table_attributes(
            project_id, model_id, event_table, None, None, None, None, None, user,
        )
        assert {a.name: is_date_anchor_type(a.data_type) for a in attrs if a.name in expected} == expected
        dims = await dimensions.list_dimensions(
            project_id, model_id, persona_id=None, deployed_only=False, current_user=user,
        )
        assert {d.source_column_name: (d.is_time_dim, is_date_anchor_type(d.data_type))
                for d in dims if d.id != manual.id and d.source_column_name in expected} == {
            name: (flag, flag) for name, flag in expected.items()
        }


async def _prove_filtered_imports(
    monkeypatch, session, db_url, project_id, model_id, connection_id, expected,
):
    from types import SimpleNamespace

    from sqlalchemy.engine import make_url

    from shared.connector_qualify import registered_relation_sql
    from shared.schemas.pydantic_models import UserDefinedAttributeUpdate
    from shared.security.credential_crypto import encrypt_json
    from shared.semantic.named_set_binding import aggregate_expression
    from shared.source_executor import execute_source_sql_scalar
    from src.api import table_attributes, user_defined_attributes
    from tests.conftest import async_gen_from
    from .test_versioning_consistency_db import _admit_test_tenant, _discover_from_source_catalogue

    table = (await session.scalars(select(ModelTable).where(ModelTable.model_id == model_id))).one()
    relation = registered_relation_sql(table.physical_name)
    await session.execute(text(f"""
        CREATE TABLE {relation} (
            id integer, status text, sales_channel text, customer_code text,
            amount numeric, comment_text text
        )
    """))
    await session.execute(text(f"""
        INSERT INTO {relation} VALUES
        (1, 'completed', 'online', 'ABC', 12, 'approved'),
        (2, 'completed', 'retail', 'abc', 8, NULL),
        (3, 'cancelled', 'test', 'XYZ', 100, 'excluded')
    """))
    url = make_url(db_url)
    connection = await session.get(ProjectConnection, connection_id)
    connection.encrypted_credentials = encrypt_json({
        "host": url.host, "port": url.port or 5432, "database": url.database,
        "user": url.username, "password": url.password or "",
    })
    await session.commit()

    tenant = f"import-proof-{model_id.hex}"
    user = SimpleNamespace(tenant_id=tenant)
    _admit_test_tenant(monkeypatch, tenant)
    _discover_from_source_catalogue(monkeypatch)
    monkeypatch.setattr(table_attributes, "get_tenant_db", async_gen_from(session))
    monkeypatch.setattr(user_defined_attributes, "get_tenant_db", async_gen_from(session))
    discovered = await user_defined_attributes._current_source_columns(
        session, table=table, project_id=project_id, current_user=user,
    )
    await table_attributes.sync_columns(
        project_id=project_id, model_id=model_id, table_id=table.id,
        body=[table_attributes.ColumnSyncItem.model_validate(column) for column in discovered.values()],
        current_user=user,
    )

    measures = (await session.scalars(select(Measure).where(
        Measure.model_id == model_id, Measure.name.in_(expected),
    ))).all()
    assert {measure.name for measure in measures} == set(expected)
    for measure in measures:
        assert measure.source_column_id is None
        response = await user_defined_attributes.update_user_defined_attribute(
            project_id=project_id, model_id=model_id, table_id=table.id,
            attr_id=measure.user_defined_attribute_id,
            body=UserDefinedAttributeUpdate(revalidate=True), current_user=user,
        )
        assert response.validated is True
        if measure.name == "completed_customers":
            assert response.output_data_type == "varchar"
        aggregation = aggregate_expression("filtered_value", measure.default_agg)
        actual = await execute_source_sql_scalar(
            connection,
            f"SELECT {aggregation} FROM (SELECT {response.expression} AS filtered_value FROM {relation}) AS imported",
            tenant_slug=tenant,
        )
        assert actual == expected[measure.name], measure.name


def _seed_adapter(name):
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[5]
    paths = {
        "acme": "tessallite/scripts/seed_acme_demo_project.py",
        "legacy": "tessallite/scripts/seed_acme_demo_models.py",
        "community": "deploy/demo-tenant/seed_demo_project.py",
        "hosted": "deploy/hosted-demo/modely/reseed_model.py",
    }
    import sys
    path = root / paths[name]
    spec = importlib.util.spec_from_file_location("import_adapter_" + name, path)
    module = importlib.util.module_from_spec(spec)
    # A seed script imports its sibling modules as it does when run directly.
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    return module


async def _two_model_bundle(db):
    from shared.model_snapshot.project_serialiser import export_project
    from tests.integration.test_phase1_declarations_db import _seed_declarations
    fixture = await _seed_declarations(db)
    bundle = await export_project(fixture.project_id, db, tenant_slug="import-fixture",
        sections={"connections", "conformed_dimensions", "cross_model_recipes"})
    for snapshot in bundle["models"]:
        snapshot["model"]["slug"] = "modely" if snapshot["model"]["id"] == str(fixture.model_id) else "onboarding"
    # The composite's home declaration and both operands are imported together.
    return fixture, bundle


async def _project_adapter_import(name, db, bundle, slug, monkeypatch):
    from shared.model_snapshot.project_rehydrator import import_project
    if name == "product":
        return await import_project(bundle, db, project_slug_override=slug)
    module = _seed_adapter(name)
    if name == "community":
        from shared.config.settings import get_settings
        monkeypatch.setattr(module, "MODEL_SLUGS", ("modely", "onboarding"))
        return await module._import_bundle(db, bundle, project_slug=slug,
            dsn=_db_url(), system_key=get_settings().CREDENTIAL_ENCRYPTION_KEY)
    if name == "legacy":
        return await module._import_bundle(db, bundle, project_slug=slug, actor=_LEGACY_ACTOR)
    return await module._import_bundle(db, bundle, project_slug=slug)


_LEGACY_ACTOR = "legacy-seed-modeller@example.com"


async def _assert_legacy_actor_is_project_admin(db, project_id):
    # Bug-11527: a new project must not be created without an administrator.
    from shared.db.models import UserAccessBinding
    bindings = list((await db.execute(select(UserAccessBinding).where(
        UserAccessBinding.project_id == project_id, UserAccessBinding.model_id.is_(None)))).scalars())
    assert [(row.user_identity, row.role) for row in bindings] == [(_LEGACY_ACTOR, "admin")]


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["product", "acme", "legacy", "community"])
@pytest.mark.parametrize("break_second", [False, True])
async def test_project_seed_adapters_share_cross_model_import_and_atomic_new_targets(tenant_schema_pool, monkeypatch, adapter, break_second):
    from copy import deepcopy
    from shared.db.models import ProjectCrossModelRecipe
    from shared.model_snapshot.rehydrator import SnapshotVersionError
    from tests.integration.test_versioning_consistency_db import _isolated_schema
    if not _db_url():
        pytest.skip("no importer DB URL configured")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as source:
            fixture, bundle = await _two_model_bundle(source)
            original_ids = set((await source.execute(select(Model.id).where(Model.project_id == fixture.project_id))).scalars())
        slug = "import_copy_" + uuid.uuid4().hex[:12]
        candidate = deepcopy(bundle)
        if break_second:
            candidate["models"][1]["schema_version"] = 99999
        async with factory() as target:
            target.info["tenant_id"] = _schema
            if break_second:
                with pytest.raises(SnapshotVersionError, match="exceeds runtime"):
                    await _project_adapter_import(adapter, target, candidate, slug, monkeypatch)
                await target.rollback()
            else:
                result = await _project_adapter_import(adapter, target, candidate, slug, monkeypatch)
                await target.commit()
                # DTO warnings must be deliberately serialised by CLI reports.
                import json
                json.dumps({**result, "warnings": [warning.model_dump(mode="json") for warning in result["warnings"]]})
        async with factory() as fresh:
            project = (await fresh.execute(select(Project).where(Project.slug == slug))).scalar_one_or_none()
            assert set((await fresh.execute(select(Model.id).where(Model.project_id == fixture.project_id))).scalars()) == original_ids
            if break_second:
                assert project is None
                return
            assert project.id != fixture.project_id
            if adapter == "legacy":
                await _assert_legacy_actor_is_project_admin(fresh, project.id)
            models = list((await fresh.execute(select(Model).where(Model.project_id == project.id))).scalars())
            assert len(models) == len(bundle["models"])
            target_ids = {model.id for model in models}
            assert not target_ids & original_ids
            assert all(model.deployed_version_id is None for model in models)
            recipe = (await fresh.execute(select(ProjectCrossModelRecipe).where(ProjectCrossModelRecipe.project_id == project.id))).scalar_one()
            assert recipe.id != fixture.recipe_id
            assert {uuid.UUID(operand["model_id"]) for operand in recipe.semantic_program["operands"]} == target_ids
            for operand in recipe.semantic_program["operands"]:
                for measure_id in operand["measure_ids"]:
                    measure = await fresh.get(Measure, uuid.UUID(measure_id))
                    assert measure.model_id == uuid.UUID(operand["model_id"])
            assert (await fresh.get(Model, fixture.foreign_model_id)).project_id == fixture.foreign_project_id


@pytest.mark.asyncio
async def test_legacy_seed_preserves_empty_topology_connections_and_existing_models(tenant_schema_pool):
    from tests.integration.test_versioning_consistency_db import _isolated_schema
    if not _db_url():
        pytest.skip("no importer DB URL configured")
    module = _seed_adapter("legacy")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            db.info["tenant_id"] = "group8"
            _fixture, bundle = await _two_model_bundle(db)
            topology = Project(slug="topology_" + uuid.uuid4().hex[:12], display_name="Existing topology")
            db.add(topology)
            await db.flush()
            expected_connections = []
            for stub in [*bundle["connections"], {"display_name": "Unrelated bootstrap connection", "connection_type": "postgresql", "config": {"sentinel": True}}]:
                connection = ProjectConnection(project_id=topology.id, display_name=stub["display_name"], connection_type=stub["connection_type"], encrypted_credentials=b"fixture", config=stub.get("config") or {})
                db.add(connection)
                await db.flush()
                expected_connections.append((connection.id, connection.config))
            await db.commit()
            imported = await module._import_bundle(db, bundle, project_slug=topology.slug, actor=_LEGACY_ACTOR)
            await db.commit()
            assert imported["project_id"] == str(topology.id)
            db.add(Model(project_id=topology.id, slug="unrelated", display_name="Keep me", seed=uuid.uuid4().hex))
            await db.commit()
        async with factory() as fresh:
            ids_before = set((await fresh.execute(select(Model.id).where(Model.project_id == topology.id))).scalars())
            result = await module._import_bundle(fresh, bundle, project_slug=topology.slug, actor=_LEGACY_ACTOR)
            assert result["status"] == "skipped" and result["models_imported"] == 0
            assert not fresh.new and not fresh.dirty
            assert set((await fresh.execute(select(Model.id).where(Model.project_id == topology.id))).scalars()) == ids_before
            connections = list((await fresh.execute(select(ProjectConnection).where(ProjectConnection.project_id == topology.id))).scalars())
            assert {(row.id, str(row.config)) for row in connections} == {(identity, str(config)) for identity, config in expected_connections}


@pytest.mark.asyncio
async def test_legacy_seed_refuses_partial_project_before_any_mutation(tenant_schema_pool):
    from tests.integration.test_versioning_consistency_db import _isolated_schema
    if not _db_url():
        pytest.skip("no importer DB URL configured")
    module = _seed_adapter("legacy")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            fixture, bundle = await _two_model_bundle(db)
            project = Project(slug="partial_" + uuid.uuid4().hex[:12], display_name="Working project")
            db.add(project)
            await db.flush()
            model = Model(project_id=project.id, slug=bundle["models"][0]["model"]["slug"], display_name="Working model", seed=uuid.uuid4().hex)
            db.add(model)
            await db.commit()
            with pytest.raises(ValueError, match="partially populated.*--project-slug NEW"):
                await module._import_bundle(db, bundle, project_slug=project.slug, actor=_LEGACY_ACTOR)
            assert not db.new and not db.dirty and not db.deleted
        async with factory() as fresh:
            assert (await fresh.get(Project, project.id)).display_name == "Working project"
            models = list((await fresh.execute(select(Model).where(Model.project_id == project.id))).scalars())
            assert [(row.id, row.display_name) for row in models] == [(model.id, "Working model")]
            assert await fresh.get(Model, fixture.foreign_model_id) is not None


@pytest.mark.asyncio
async def test_native_import_and_hosted_adapter_create_a_fresh_undeployed_model(client, monkeypatch, tenant_schema_pool, override_auth):
    """Bug-13238: a model copy stays linked to shared dimensions other models own,
    replicates the ones its source owns (new identity owned by the copy, same
    name) and isolates its own rows; replacing the source keeps its identities.
    Bug-18006, Bug-14710 and Bug-14709: invalid hierarchy definitions refuse the copy.
    Bug-19720: a composite measure is copied, and its program is named after the copy.
    """
    from copy import deepcopy
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import (
        ConformedDimension, FactGroup, FactGroupDimensionBinding, FactGroupTableBinding,
        HierarchyDefinition, HierarchyLevel, ProjectCrossModelRecipe,
    )
    from shared.model_snapshot.cascade_delete import delete_model_cascade
    from shared.model_snapshot.serialiser import snapshot_model
    from tests.integration.test_table_classification_db import _seed, _patch_sessions
    from tests.integration.test_versioning_consistency_db import _isolated_schema
    from src.api import import_export, tables
    if not _db_url():
        pytest.skip("no importer DB URL configured")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as source:
            project_id, original_id, _source, table_id, column_ids, *_ = await _seed(source)
            await acquire_model_definition_lock(source, original_id)
            (await source.get(Project, project_id)).slug = "project1"
            (await source.get(Model, original_id)).slug = "modely"
            (await source.get(ModelTable, table_id)).physical_name = "demo_data.payment_transaction"
            for column_id in column_ids:
                (await source.get(ModelColumn, column_id)).source_collation = "__database_default__"
            source.add(ModelTable(model_id=original_id, source_id=_source,
                                  physical_name="demo_data.calendar", alias="calendar",
                                  display_name="Calendar", table_type="dimension"))
            group = FactGroup(model_id=original_id, name="Fact", slug="fact")
            dimension = Dimension(model_id=original_id, name="other", source_column_id=column_ids[1])
            # The linked dimension is owned by another model of the project (Bug-13238).
            owner_model = Model(project_id=project_id, slug=f"owner-{uuid.uuid4().hex[:8]}",
                                display_name="Owner", seed=uuid.uuid4().hex)
            source.add(owner_model)
            await source.flush()
            identity = ConformedDimension(project_id=project_id, owner_model_id=owner_model.id,
                                          name="other", display_name="Other")
            own_dimension = Dimension(model_id=original_id, name="own", source_column_id=column_ids[0])
            own_identity = ConformedDimension(project_id=project_id, owner_model_id=original_id,
                name="own", display_name="Own")
            source.add_all([group, dimension, identity, own_dimension, own_identity])
            await source.flush()
            source.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table_id))
            binding = FactGroupDimensionBinding(model_id=original_id, fact_group_id=group.id,
                dimension_id=dimension.id, conformed_dimension_id=identity.id)
            source.add(binding)
            source.add(FactGroupDimensionBinding(model_id=original_id, fact_group_id=group.id,
                dimension_id=own_dimension.id, conformed_dimension_id=own_identity.id))
            segments = [
                {"name": "Account", "start": 3, "length": 2},
                {"name": "Group", "start": 1, "length": 2},
            ]
            config = {"mode": "positional", "segments": segments}
            hierarchy = HierarchyDefinition(
                model_id=original_id, type="segment", name="Account code", segment_config=config,
            )
            source.add(hierarchy)
            await source.flush()
            source.add_all([
                HierarchyLevel(
                    hierarchy_id=hierarchy.id, name=segment["name"], ordinal=index,
                    key_attribute_id=column_ids[index], key_attribute_source="physical_column",
                )
                for index, segment in enumerate(segments)
            ])
            operands = [
                {"id": str(uuid.uuid4()), "name": row.name, "model_id": str(original_id),
                 "fact_group_id": str(group.id), "measure_ids": [str(row.id)], "dimension_bindings": []}
                for row in (await source.scalars(select(Measure).where(
                    Measure.model_id == original_id).order_by(Measure.name))).all()[:2]
            ]
            program = ProjectCrossModelRecipe(
                project_id=project_id, name="composite:modely.gap", parameters=[], steps=[],
                semantic_program={
                    "kind": "composite_measure", "operands": operands,
                    "output": {"shape": "measure", "alignment": [],
                               "columns": [{"name": "gap", "data_type": "numeric", "source": None}]},
                    "combine": {"op": "sub", "args": [
                        {"ref": {"operand_id": operand["id"], "measure_id": operand["measure_ids"][0]}}
                        for operand in operands
                    ]},
                },
            )
            source.add(program)
            await source.flush()
            source.add(Measure(model_id=original_id, name="gap", measure_type="composite", default_agg="sum",
                               data_type="numeric", is_additive=False, semantic_program_id=program.id))
            await source.commit()
            original_identity_id, original_binding_id, original_dimension_id = identity.id, binding.id, dimension.id
            own_identity_id = own_identity.id
            original = await source.get(Model, original_id)
            original_seed, original_slug = original.seed, original.slug
            source_snapshot = await snapshot_model(original_id, source, include_aggregates=True)
            original_measure_ids = {uuid.UUID(row["id"]) for row in source_snapshot["measures"]}
            connection_ids = {row["project_connection_id"] for family in ("data_sources", "data_targets") for row in source_snapshot[family]}
        # Reuse the committed source and snapshot; replacement runs last.
        for adapter in ("api", "hosted", "legacy_native", "hosted_replace"):
            snapshot = deepcopy(source_snapshot)
            target_slug = f"copy_model_{adapter}"
            mapping = {str(value): str(value) for value in connection_ids}
            if adapter == "api":
                _patch_sessions(monkeypatch, factory)
                monkeypatch.setattr(import_export, "get_tenant_db", tables.get_tenant_db)
                # Unrelated network notifications are outside the metadata boundary.
                monkeypatch.setattr(import_export, "trigger_model_refresh", AsyncMock())
                path = f"/api/v1/projects/{project_id}/models/snapshot-import"
                payload = {
                    "bundle": {"schema_version": 1, "export_format": "tessallite-model/v1",
                        "exported_at": datetime.now(timezone.utc).isoformat(),
                        "exported_from": {"model_id": str(original_id)},
                        "model_slug": target_slug, "model_display_name": "Copied model", "snapshot": snapshot},
                    "target_project_id": str(project_id), "target_slug": target_slug,
                    "target_display_name": "Copied model", "connection_mapping": mapping,
                }
                invalid = deepcopy(payload)
                invalid_hierarchy, = invalid["bundle"]["snapshot"]["hierarchies"]
                invalid_hierarchy["name"] = ""
                invalid_hierarchy["levels"][0]["name"] = " \t"
                for invalid_config, field in (
                    ({"mode": "regex"}, "mode"),
                    ({"mode": "delimiter", "delimiter": "--"}, "delimiter"),
                    ({**config, "segments": [segments[0], {**segments[1], "start": 2}]}, "segments"),
                ):
                    invalid_hierarchy["segment_config"] = invalid_config
                    refused = await client.post(path, json=invalid)
                    assert refused.status_code == 400, refused.text
                    detail = refused.json()["detail"]
                    assert "hierarchies[0].name:" in detail
                    assert "hierarchies[0].levels[0].name:" in detail
                    assert f"hierarchies[0].segment_config.{field}:" in detail
                    async with factory() as fresh:
                        assert set((await fresh.scalars(select(Model.id).where(
                            Model.project_id == project_id,
                        ))).all()) == {original_id, owner_model.id}
                response = await client.post(path, json=payload)
                assert response.status_code == 200, response.text
                copied_id = uuid.UUID(response.json()["model_id"])
            elif adapter == "legacy_native":
                async with factory() as target:
                    target.info["tenant_id"] = _schema
                    stubs = list((await target.execute(select(ProjectConnection).where(ProjectConnection.project_id == project_id))).scalars())
                    envelope = {"export_format": "tessallite-model/v1", "model_slug": target_slug, "model_display_name": "Copied model",
                        "snapshot": snapshot, "connections_required": [{"id": str(row.id), "display_name": row.display_name, "connection_type": row.connection_type, "config": row.config} for row in stubs]}
                    envelope["snapshot"]["model"].update(slug=target_slug, display_name="Copied model")
                    result = await _seed_adapter("legacy")._import_bundle(target, envelope, actor=_LEGACY_ACTOR, project_slug="native_copy_" + uuid.uuid4().hex[:12])
                    copied_id = uuid.UUID(result["id_map"]["models"][str(original_id)])
                    await target.commit()
                    await _assert_legacy_actor_is_project_admin(target, uuid.UUID(result["project_id"]))
            else:
                from shared.db.models import DataTarget
                from src.api import hosted_modely

                replacing = adapter == "hosted_replace"
                request = _seed_adapter("hosted")._import_snapshot(
                    project_id, payload["bundle"], snapshot, mapping,
                    slug=original_slug if replacing else target_slug, display="Copied model",
                    replace_id=original_id if replacing else None,
                )
                if replacing:
                    refused = await client.post(path, json=request)
                    assert refused.status_code == 403
                    monkeypatch.setattr(override_auth, "role", "tenant_admin")
                    monkeypatch.setattr(override_auth, "tenant_id", "acme-demo")
                    assert (await client.post(path, json=request)).status_code == 400
                    monkeypatch.setattr(import_export, "consistent_read_session", lambda _: factory())
                    base = f"/api/v1/projects/{project_id}/models/{original_id}"

                    async def back_up():
                        exported = await client.get(f"{base}/snapshot-export")
                        assert exported.status_code == 200, exported.text
                        request["backup_definition_hash"] = exported.json()["definition_hash"]

                    async def edit_dimension(description):
                        edited = await client.patch(f"{base}/dimensions/{original_dimension_id}",
                                                    json={"description": description})
                        assert edited.status_code == 200, edited.text
                        return {}

                    async def check_preserved(description):
                        refused = await client.post(path, json=request)
                        assert refused.status_code == 409 and "new backup" in refused.text, refused.text
                        async with factory() as fresh:
                            assert (await fresh.get(Dimension, original_dimension_id)).description == description

                    await back_up()
                    await edit_dimension("before maintenance")
                    await check_preserved("before maintenance")
                    await back_up()
                    async def concurrent_edit(*args):
                        return await edit_dimension("during maintenance")

                    monkeypatch.setattr(hosted_modely, "_reconcile_source_fixture", concurrent_edit)
                    await check_preserved("during maintenance")
                    await back_up()
                    # A writer can commit while the independent fixture transaction runs.
                    async def concurrent_refresh(_db, connection, _contract):
                        async with factory() as writer:
                            await acquire_model_definition_lock(writer, original_id)
                            dest = DataTarget(model_id=original_id, project_connection_id=connection.id,
                                              target_type="postgresql", display_name="local")
                            writer.add(dest)
                            await writer.flush()
                            writer.add(AggregateDefinition(model_id=original_id, target_id=dest.id,
                                                           physical_table_name="still_in_use"))
                            await writer.commit()
                        return {}

                    monkeypatch.setattr(hosted_modely, "_reconcile_source_fixture", concurrent_refresh)
                    conflict = await client.post(path, json=request)
                    assert conflict.status_code == 409 and "aggregates" in conflict.text, conflict.text
                    async with factory() as cleanup:
                        await acquire_model_definition_lock(cleanup, original_id)
                        artifact = (await cleanup.scalars(select(AggregateDefinition).where(
                            AggregateDefinition.model_id == original_id))).one()
                        assert artifact.physical_table_name == "still_in_use"
                        await cleanup.delete(artifact)
                        await cleanup.commit()
                    await back_up()  # The concurrent writer also added a target.
                    monkeypatch.setattr(hosted_modely, "_reconcile_source_fixture", AsyncMock(return_value={}))
                response = await client.post(path, json=request)
                assert response.status_code == 200, response.text
                copied_id = uuid.UUID(response.json()["model_id"])
            async with factory() as fresh:
                copied = await fresh.get(Model, copied_id)
                replacing = adapter == "hosted_replace"
                assert (copied_id == original_id) is replacing
                assert (copied.slug, copied.display_name, copied.deployed_version_id) == (original_slug if replacing else target_slug, "Copied model", None)
                assert (copied.seed == original_seed) is replacing
                collations = select(ModelColumn.source_collation).join(ModelTable, ModelColumn.model_table_id == ModelTable.id)
                assert set((await fresh.scalars(collations.where(ModelTable.model_id == copied_id))).all()) == {"__unknown__"}
                copied_measures = list((await fresh.execute(select(Measure).where(Measure.model_id == copied_id))).scalars())
                assert {row.name for row in copied_measures} == {row["name"] for row in snapshot["measures"]}
                assert {row.id for row in copied_measures}.isdisjoint(original_measure_ids)
                gap = next(row for row in copied_measures if row.name == "gap")
                copied_program = await fresh.get(ProjectCrossModelRecipe, gap.semantic_program_id)
                # A project import creates a new project, where the name is still free.
                named_after = original_slug if adapter == "legacy_native" else copied.slug
                assert copied_program.name == f"composite:{named_after}.gap"
                assert {
                    measure_id for operand in copied_program.semantic_program["operands"]
                    for measure_id in operand["measure_ids"]
                } <= {str(row.id) for row in copied_measures}
                copied_hierarchy = (await fresh.scalars(select(HierarchyDefinition).where(
                    HierarchyDefinition.model_id == copied_id,
                ))).one()
                assert (copied_hierarchy.name, copied_hierarchy.segment_config) == ("Account code", config)
                copied_levels = (await fresh.scalars(select(HierarchyLevel).where(
                    HierarchyLevel.hierarchy_id == copied_hierarchy.id,
                ).order_by(HierarchyLevel.ordinal))).all()
                assert [level.name for level in copied_levels] == [segment["name"] for segment in segments]
                copied_binding = (await fresh.execute(select(FactGroupDimensionBinding).join(
                    Dimension, Dimension.id == FactGroupDimensionBinding.dimension_id).where(
                    FactGroupDimensionBinding.model_id == copied_id, Dimension.name == "other",
                ))).scalar_one()
                assert copied_binding.id != original_binding_id
                assert copied_binding.dimension_id != original_dimension_id
                copied_dimension = await fresh.get(Dimension, copied_binding.dimension_id)
                assert (copied_dimension.model_id, copied_dimension.name) == (copied_id, "other")
                copied_identity = await fresh.get(ConformedDimension, copied_binding.conformed_dimension_id)
                assert (copied_identity.project_id, copied_identity.name) == (copied.project_id, "other")
                assert (copied_identity.id == original_identity_id) is (adapter != "legacy_native")
                if adapter != "legacy_native":
                    assert copied_identity.owner_model_id == owner_model.id
                own_binding = (await fresh.execute(select(FactGroupDimensionBinding).join(
                    Dimension, Dimension.id == FactGroupDimensionBinding.dimension_id).where(
                    FactGroupDimensionBinding.model_id == copied_id, Dimension.name == "own",
                ))).scalar_one()
                own_copy = await fresh.get(ConformedDimension, own_binding.conformed_dimension_id)
                assert (own_copy.name, own_copy.owner_model_id) == ("own", copied_id)
                assert (own_copy.id == own_identity_id) is replacing
                if not replacing:
                    source_own = await fresh.get(ConformedDimension, own_identity_id)
                    assert (source_own.name, source_own.owner_model_id) == ("own", original_id)
                if not replacing:
                    original = await fresh.get(Model, original_id)
                    assert original.slug == original_slug and original.seed == original_seed
                    assert (await fresh.get(Dimension, original_dimension_id)).model_id == original_id
                    assert await fresh.get(FactGroupDimensionBinding, original_binding_id) is not None
        # A composite measure takes its program with it: restored with a version,
        # removed with the model. A calculation of several models is left alone.
        async with factory() as db:
            db.info["tenant_id"] = _schema
            await acquire_model_definition_lock(db, original_id)
            version = await snapshot_model(original_id, db)
            saved, = version["semantic_programs"]
            program_id = uuid.UUID(saved["id"])
            shared_id = uuid.uuid4()
            version["semantic_programs"].append({**saved, "id": str(shared_id), "name": "shared"})
            await db.execute(delete(Measure).where(Measure.semantic_program_id == program_id))
            await db.execute(delete(ProjectCrossModelRecipe).where(ProjectCrossModelRecipe.id == program_id))
            for _ in range(2):  # The second restore replaces an edited program.
                await rehydrate_into_live(original_id, version, db, mode=RehydrationMode.RESTORE,
                                          restore_governance=False, restore_shared_calculations=False)
                await db.commit()
                await acquire_model_definition_lock(db, original_id)
                restored = await db.get(ProjectCrossModelRecipe, program_id, populate_existing=True)
                assert (restored.name, restored.semantic_program) == (saved["name"], saved["semantic_program"])
                assert await db.get(ProjectCrossModelRecipe, shared_id) is None
                restored.semantic_program = {**restored.semantic_program, "combine": {"const": 1}}
                await db.flush()
            await db.commit()
            assert await delete_model_cascade(db, original_id) == []
            await db.commit()
        async with factory() as fresh:
            assert await fresh.get(ProjectCrossModelRecipe, program_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [False, True])
async def test_native_import_connection_mapping_refuses_foreign_or_malformed_before_creation(tenant_schema_pool, malformed):
    from shared.model_snapshot.rehydrator import ModelImportError, import_model_snapshot
    from tests.integration.test_cascade_delete_model_lock_db import _seed_project
    from tests.integration.test_versioning_consistency_db import _isolated_schema
    if not _db_url():
        pytest.skip("no importer DB URL configured")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project_id, _connection = await _seed_project(db)
            _other_project, foreign_connection = await _seed_project(db)
            await db.commit()
            with pytest.raises(ModelImportError) as refused:
                await import_model_snapshot({"model": {}}, db, project_id=project_id,
                    target_slug="refused_copy", target_display_name="Refused",
                    connection_mapping={str(uuid.uuid4()): "not-a-uuid" if malformed else str(foreign_connection)})
            assert refused.value.status_code == (422 if malformed else 400)
            assert not db.new
        async with factory() as fresh:
            assert list((await fresh.execute(select(Model).where(Model.project_id == project_id))).scalars()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("family,key", [
    ("hierarchies", "levels"), ("fact_groups", "table_bindings"),
    ("conformed_dimensions", "bindings"), ("glossary_entries", "synonyms"),
    ("glossary_entries", "attachments"), ("source_statistics", "columns"),
    ("aggregates", "columns"), ("pockets", "predicates"),
    ("hierarchies", "attributes"), ("aggregates", "quantile_coverage"),
])
@pytest.mark.parametrize("malformed", [{}, "", False, 0, None, ["invalid"]])
async def test_restore_refuses_malformed_nested_rows_before_mutation(
    tenant_schema_pool, family, key, malformed,
):
    from copy import deepcopy
    from shared.db.models import HierarchyDefinition, HierarchyLevel
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.model_snapshot.serialiser import snapshot_model
    from tests.integration.test_table_classification_db import _seed
    from tests.integration.test_versioning_consistency_db import _isolated_schema

    if not _db_url():
        pytest.skip("requires an explicit disposable database")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            _project, model_id, _source, _table, columns, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model_id)
            hierarchy = HierarchyDefinition(model_id=model_id, name="Keep hierarchy", type="explicit")
            db.add(hierarchy)
            await db.flush()
            level = HierarchyLevel(hierarchy_id=hierarchy.id, name="Keep level", ordinal=0,
                                   key_attribute_id=columns[0], key_attribute_source="physical_column")
            db.add(level)
            await db.commit()
            await acquire_model_definition_lock(db, model_id)
            original = await snapshot_model(model_id, db)
            candidate = deepcopy(original)
            candidate["model"]["display_name"] = "Must not replace existing model"
            if key == "attributes":
                candidate["hierarchies"][0]["levels"][0][key] = malformed
                path = "hierarchies[0].levels[0].attributes"
            else:
                if not candidate.get(family):
                    candidate[family] = [{}]
                candidate[family][0][key] = malformed
                path = f"{family}[0].{key}"
            with pytest.raises(SnapshotSchemaError) as refusal:
                await rehydrate_into_live(model_id, candidate, db, mode=RehydrationMode.RESTORE)
            assert path in str(refusal.value)
            # Commit after refusal: rollback must not be what preserves the definitions.
            await db.commit()
        async with factory() as fresh:
            restored = await snapshot_model(model_id, fresh)
            original.pop("exported_at", None)
            restored.pop("exported_at", None)
            assert restored == original


@pytest.mark.asyncio
@pytest.mark.parametrize("family,malformed", [
    (family, malformed)
    for family in ["model", "model_alias_map", "refresh_sla_config", "ai_scheduler_config", "model_settings"]
    for malformed in ["invalid", [], ["invalid"], False, 0]
] + [
    pytest.param("model_settings", None, id="model_settings_null"),
    pytest.param("joins", None, id="joins_null"),
])
async def test_snapshot_import_api_refuses_malformed_section_without_creation(
    client, monkeypatch, tenant_schema_pool, family, malformed,
):
    from datetime import datetime, timezone
    from shared.model_snapshot import SNAPSHOT_SCHEMA_VERSION
    from src.api import import_export, tables
    from tests.integration.test_table_classification_db import _seed, _patch_sessions
    from tests.integration.test_versioning_consistency_db import _isolated_schema

    if not _db_url():
        pytest.skip("requires an explicit disposable database")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project_id, model_id, *_ = await _seed(db)
        _patch_sessions(monkeypatch, factory)
        monkeypatch.setattr(import_export, "get_tenant_db", tables.get_tenant_db)
        response = await client.post(f"/api/v1/projects/{project_id}/models/snapshot-import", json={
            "bundle": {"schema_version": SNAPSHOT_SCHEMA_VERSION, "export_format": "tessallite-model/v1",
                       "exported_at": datetime.now(timezone.utc).isoformat(), "exported_from": {},
                       "model_slug": "copy", "model_display_name": "Copy",
                       "snapshot": {"schema_version": SNAPSHOT_SCHEMA_VERSION, "model": {}, family: malformed}},
            "target_project_id": str(project_id), "target_slug": "copy", "target_display_name": "Copy",
        })
        assert response.status_code == 400, response.text
        expected_shape = "a list of objects" if family == "joins" else "an object"
        assert f"{family}: expected {expected_shape}" in response.json()["detail"]
        async with factory() as fresh:
            assert list((await fresh.execute(select(Model.id))).scalars()) == [model_id]


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "execute"])
@pytest.mark.parametrize("mode", ["create", "replace"])
@pytest.mark.parametrize("malformed", ["invalid", ["invalid"], True, 1, [], False, 0, None])
async def test_project_import_api_refuses_malformed_model_without_mutation(
    tenant_schema_pool, monkeypatch, dry_run, mode, malformed,
):
    import httpx
    from unittest.mock import AsyncMock
    from src.api import project_import_export as api
    from src.auth.middleware import CurrentUser
    from src.main import app

    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} for real project import")
    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        project_id, connection_id = await _seed_project(session)
        original_model_id = uuid.uuid4()
        project = await session.get(Project, project_id)
        session.add(Model(id=original_model_id, project_id=project_id, slug="original",
                          display_name="Original", seed="fixture"))
        await session.commit()
        factory = async_sessionmaker(session.bind, expire_on_commit=False)

        async def tenant_db(_tenant):
            async with factory() as db:
                yield db

        monkeypatch.setattr(api, "get_tenant_db", tenant_db)
        monkeypatch.setattr(api, "enforce_import_model_cap", AsyncMock())
        user = CurrentUser(user_id="fixture", tenant_id="group8", email="importer@example.test",
                           role="tenant_admin", roles=["tenant_admin"])
        app.dependency_overrides[api.require_tenant_admin] = lambda: user
        app.dependency_overrides[api.forbid_embed_user] = lambda: user
        bundle = {
            "schema_version": 2, "export_format": "tessallite-project/v1", "included_sections": [],
            "project": {"slug": project.slug if mode == "replace" else "copy", "display_name": "Changed"},
            "models": [{"schema_version": 16, "model": malformed}],
        }
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post("/api/v1/projects/import", json={
                    "bundle": bundle, "mode": mode, "dry_run": dry_run,
                })
            assert response.status_code == 422, response.text
            assert "models[0]: model: expected an object" in response.json()["detail"]
        finally:
            app.dependency_overrides.pop(api.require_tenant_admin, None)
            app.dependency_overrides.pop(api.forbid_embed_user, None)
        async with factory() as fresh:
            assert (await fresh.execute(select(Project.id, Project.display_name))).all() == [(project_id, "Importer Harness")]
            assert (await fresh.execute(select(Model.id, Model.display_name))).all() == [(original_model_id, "Original")]
            assert (await fresh.execute(select(ProjectConnection.id))).scalars().all() == [connection_id]


# A malformed value in a correctly shaped row: (section, row, refusal).
_MALFORMED_FIELDS = {
    "credentials": ("connections", {
        "id": str(uuid.uuid4()), "display_name": "Harness Source",
        "connection_type": "postgresql", "config": {}, "credentials": ["c2VjcmV0"],
    }, "connections[0].credentials must be nonempty base64 encrypted data"),
    "api_key": ("llm_configs", {
        "id": str(uuid.uuid4()), "provider": "openai", "display_name": "Answer",
        "model_name": "example", "config": {}, "api_key": ["c2VjcmV0"],
    }, "llm_configs[0].api_key must be nonempty base64 encrypted data"),
    "webhook_signing_secret": ("agent_config", {
        "config": {"enabled": False, "webhook_signing_secret": ["c2VjcmV0"]}, "models": [],
    }, "agent_config.config.webhook_signing_secret must be nonempty base64 encrypted data"),
    "model_slug": ("access_bindings", {
        "user_identity": "importer@example.test", "role": "viewer", "model_slug": [],
    }, "access_bindings[0].model_slug must be a model slug"),
}


@pytest.mark.parametrize(
    ("dry_run", "problem"),
    [
        pytest.param(True, "provider", id="preview-refusal"),
        pytest.param(False, "provider", id="execute-refusal"),
        pytest.param(True, None, id="preview-rollback"),
        *[(preview, section) for preview in (True, False)
          for section in ("connections", "llm_configs", "agent_config", "models", *_MALFORMED_FIELDS)],
    ],
)
async def test_project_import_preview_validation_and_rollback(
    tenant_schema_pool, monkeypatch, dry_run, problem,
):
    """The preview matches import validation and rolls back a valid replacement.

    Covers Bug-13748, a bundle without its models list (Bug-18512), and a
    malformed secret (Bug-18398) or access-binding scope (Bug-18399), each
    refused by preview and import with its path.
    """
    import httpx
    from unittest.mock import AsyncMock
    from src.api import project_import_export as api
    from src.auth.middleware import CurrentUser
    from src.main import app

    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} for real project import")
    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        project_id, connection_id = await _seed_project(session)
        original_model_id = uuid.uuid4()
        project = await session.get(Project, project_id)
        session.add(Model(id=original_model_id, project_id=project_id, slug="original",
                          display_name="Original", seed="fixture"))
        await session.commit()
        factory = async_sessionmaker(session.bind, expire_on_commit=False)

        async def tenant_db(tenant_id):
            async with factory() as db:
                db.info["tenant_id"] = tenant_id
                yield db

        monkeypatch.setattr(api, "get_tenant_db", tenant_db)
        monkeypatch.setattr(api, "enforce_import_model_cap", AsyncMock())
        monkeypatch.setattr(api, "get_credential_fernet", lambda: Fernet(Fernet.generate_key()))
        user = CurrentUser(user_id="fixture", tenant_id="group8", email="importer@example.test",
                           role="tenant_admin", roles=["tenant_admin"])
        app.dependency_overrides[api.require_tenant_admin] = lambda: user
        app.dependency_overrides[api.forbid_embed_user] = lambda: user
        snapshots = []
        passphrase = None
        if problem == "provider":
            case = next(c for c in importer_rehydration_cases() if c.name == "yaml-roundtrip")
            snapshot = case.build_snapshot()
            unresolved = str(uuid.uuid4())
            snapshot["model"]["llm_config_id"] = unresolved
            snapshots.append(snapshot)
        bundle = {
            "schema_version": 2, "export_format": "tessallite-project/v1", "included_sections": [],
            "credentials_included": False,
            "project": {"slug": project.slug, "display_name": "Changed"}, "models": snapshots,
        }
        if problem == "provider":
            expected = f"models[0].model.llm_config_id: unresolved destination reference {unresolved}"
        elif problem == "agent_config":
            bundle["included_sections"] = [problem]
            bundle[problem] = {"config": {"enabled": True}, "models": []}
            expected = "agent_config: Cannot enable agent"
        elif problem == "models":
            del bundle["models"]
            expected = "models must be a list of model snapshots"
        elif problem in _MALFORMED_FIELDS:
            section, row, expected = _MALFORMED_FIELDS[problem]
            bundle["included_sections"] = [section]
            bundle[section] = row if section == "agent_config" else [row]
            if section != "access_bindings":
                # A valid envelope and passphrase: only the field is malformed.
                passphrase = "transfer-passphrase"
                bundle["credentials_included"] = True
                bundle["credentials_envelope"] = build_envelope(passphrase)[1]
        elif problem:
            bundle["included_sections"] = [problem]
            bundle[problem] = [None]
            expected = f"{problem}[0] must be an object"
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post("/api/v1/projects/import", json={
                    "bundle": bundle, "mode": "replace", "dry_run": dry_run, "passphrase": passphrase,
                })
            if problem:
                assert response.status_code == 422, response.text
                assert expected in response.json()["detail"]
                if problem == "agent_config":
                    assert "answer_llm_config_id" in response.text and "model_ids" in response.text
            else:
                assert response.status_code == 200, response.text
                plan = response.json()["plan"]
                assert plan["delete_counts"]["models"] == 1
                assert plan["target_project_display_name"] == "Changed"
        finally:
            app.dependency_overrides.pop(api.require_tenant_admin, None)
            app.dependency_overrides.pop(api.forbid_embed_user, None)
        async with factory() as fresh:
            assert (await fresh.execute(select(Project.id, Project.display_name))).all() == [(project_id, "Importer Harness")]
            assert (await fresh.execute(select(Model.id, Model.display_name))).all() == [(original_model_id, "Original")]
            assert (await fresh.execute(select(ProjectConnection.id))).scalars().all() == [connection_id]
            assert (await fresh.execute(select(UserAccessBinding.id))).all() == []


async def test_agent_enablement_uses_imported_references(tenant_schema_pool):
    from shared.db.models import (
        AgentJudgeRubric, LLMProviderConfig, ModelAlert, ProjectAgentConfig, ProjectAgentModel,
    )
    from shared.model_snapshot.project_rehydrator import (
        ProjectImportError, import_project, preview_project_import,
    )

    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} for real project import")
    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        project_id, connection_id = await _seed_project(session)
        project = await session.get(Project, project_id)
        await session.commit()
        snapshot = next(c for c in importer_rehydration_cases() if c.name == "yaml-roundtrip").build_snapshot()
        source_id, provider_id, rubric_id, absent_id = (str(uuid.uuid4()) for _ in range(4))
        for source in snapshot["data_sources"]:
            source["project_connection_id"] = source_id
        model_id = snapshot["model"]["id"]
        config = {
            "enabled": True, "answer_llm_config_id": provider_id, "primary_model_id": model_id,
            "judge_rubric_id": rubric_id, "judge_llm_config_id": absent_id,
        }
        bundle = {
            "schema_version": 2, "export_format": "tessallite-project/v1",
            "included_sections": ["agent_config"], "credentials_included": False,
            "project": {"slug": project.slug, "display_name": project.display_name},
            "models": [snapshot],
            "agent_config": {
                "config": config, "models": [{"model_id": model_id}],
                "judge_rubrics": [{"id": rubric_id, "name": "Quality", "sections": []}],
            },
        }
        options = {"mode": "replace", "connection_mapping": {source_id: str(connection_id)}}
        with pytest.raises(ProjectImportError, match="answer_llm_config_id"):
            await preview_project_import(bundle, session, **options)
        bundle["included_sections"].append("llm_configs")
        bundle["llm_configs"] = [{
            "id": provider_id, "provider": "openai", "display_name": "Answer", "model_name": "example",
        }]
        for operation in (preview_project_import, import_project):
            result = await operation(bundle, session, **options)
            assert any(
                warning.code == "project_import.agent_reference_missing"
                and warning.params == {"field": "agent_config.config.judge_llm_config_id", "reference": absent_id}
                for warning in result["warnings"]
            )
            if operation is preview_project_import:
                assert await session.scalar(select(ProjectAgentConfig.project_id)) is None
                assert await session.scalar(select(Model.id)) is None
        await session.commit()
        agent = await session.scalar(
            select(ProjectAgentConfig).where(ProjectAgentConfig.project_id == project_id)
        )
        assert agent.enabled and agent.judge_llm_config_id is None
        assert agent.answer_llm_config_id == await session.scalar(select(LLMProviderConfig.id))
        assert agent.judge_rubric_id == await session.scalar(select(AgentJudgeRubric.id))
        assert agent.primary_model_id == await session.scalar(select(Model.id))
        assert agent.primary_model_id == await session.scalar(select(ProjectAgentModel.model_id))
        assert str(agent.answer_llm_config_id) != provider_id
        assert str(agent.primary_model_id) != model_id
        assert await session.scalar(select(ModelAlert.id).where(
            ModelAlert.model_id == agent.primary_model_id, ModelAlert.category == "import",
            ModelAlert.detail.contains(absent_id),
        ))


async def test_project_import_restores_secrets_and_model_scoped_grants(tenant_schema_pool):
    """Encrypted secrets and access scopes survive preview and import.

    A model-scoped grant follows the exported model it names even when two
    models exchange slugs, a null scope stays project-wide, and an unknown
    model slug is skipped with a warning rather than widened (Bug-18398,
    Bug-18399, Bug-18513, Bug-14766).
    """
    import base64
    from shared.auth.project_access import effective_binding_role
    from shared.db.models import LLMProviderConfig, LocalUser
    from shared.model_snapshot.credential_envelope import fernet_from_envelope
    from shared.model_snapshot.project_rehydrator import import_project, preview_project_import
    from tests.integration.test_versioning_consistency_db import _isolated_schema

    if not _db_url():
        pytest.skip(f"Set {DB_URL_ENV} for real project import")
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as source:
            fixture, bundle = await _two_model_bundle(source)
            source.add_all([
                LocalUser(username=email, email=email, hashed_password="unusable")
                for email in ("analyst@example.test", "lead@example.test", "ghost@example.test")
            ])
            await source.commit()
        portable, envelope = build_envelope("transfer-passphrase")
        def seal(secret: bytes) -> str:
            return base64.b64encode(portable.encrypt(secret)).decode("ascii")
        for connection in bundle["connections"]:
            connection["credentials"] = seal(b'{"password": "source-secret"}')
        bundle.update({
            "credentials_included": True, "credentials_envelope": envelope,
            "llm_configs": [{"id": str(uuid.uuid4()), "provider": "openai", "display_name": "Answer",
                             "model_name": "example", "config": {}, "api_key": seal(b"provider-key")}],
            "access_bindings": [
                {"user_identity": "analyst@example.test", "role": "viewer", "model_slug": "modely"},
                {"user_identity": "lead@example.test", "role": "viewer", "model_slug": None},
                {"user_identity": "ghost@example.test", "role": "viewer", "model_slug": "retired"},
            ],
        })
        bundle["included_sections"] = [*bundle["included_sections"], "llm_configs", "access_bindings"]
        slug = "import_grants_" + uuid.uuid4().hex[:8]
        system = Fernet(Fernet.generate_key())
        options = {
            "project_slug_override": slug,
            "model_slug_overrides": {"modely": "onboarding", "onboarding": "modely"},
            "system_fernet": system,
            "passphrase_fernet": fernet_from_envelope("transfer-passphrase", envelope),
        }
        async with factory() as target:
            target.info["tenant_id"] = _schema
            for operation in (preview_project_import, import_project):
                result = await operation(bundle, target, **options)
                if operation is preview_project_import:
                    await target.rollback()
                assert [warning.params for warning in result["warnings"]
                        if warning.code == "project_import.access_binding_model_missing"] == [{"model": "retired"}]
            await target.commit()
        async with factory() as fresh:
            project = (await fresh.execute(select(Project).where(Project.slug == slug))).scalar_one()
            finance = uuid.UUID(result["id_map"]["models"][str(fixture.model_id)])
            other = next(uuid.UUID(new) for old, new in result["id_map"]["models"].items()
                         if old != str(fixture.model_id))
            assert (await fresh.get(Model, finance)).slug == "onboarding"
            roles = {
                (user, model): await effective_binding_role(
                    fresh, user, project_id=project.id, model_id=model)
                for user in ("analyst@example.test", "lead@example.test", "ghost@example.test")
                for model in (finance, other)
            }
            assert roles == {
                ("analyst@example.test", finance): "viewer", ("analyst@example.test", other): None,
                ("lead@example.test", finance): "viewer", ("lead@example.test", other): "viewer",
                ("ghost@example.test", finance): None, ("ghost@example.test", other): None,
            }
            connections = (await fresh.execute(select(ProjectConnection).where(
                ProjectConnection.project_id == project.id))).scalars().all()
            assert connections and {
                system.decrypt(row.encrypted_credentials) for row in connections
            } == {b'{"password": "source-secret"}'}
            provider = (await fresh.execute(select(LLMProviderConfig).where(
                LLMProviderConfig.project_id == project.id))).scalar_one()
            assert system.decrypt(provider.encrypted_api_key) == b"provider-key"


async def test_yaml_import_reports_and_preserves_unknown_audience(tenant_schema_pool, monkeypatch):
    import io
    import zipfile
    from unittest.mock import AsyncMock

    import httpx
    from shared.db.models import ModelAlert
    from shared.model_snapshot.yaml_serialiser import project_to_yaml, snapshot_to_yaml
    from src.api import yaml_export as api
    from src.auth.middleware import CurrentUser
    from src.main import app

    db_url = _db_url()
    if not db_url:
        pytest.skip(f"Set {DB_URL_ENV} for real YAML import")
    async with _isolated_schema_session(db_url, tenant_schema_pool) as session:
        project_id, connection_id = await _seed_project(session)
        await session.commit()
        snapshot = next(c for c in importer_rehydration_cases() if c.name == "yaml-roundtrip").build_snapshot()
        for source in snapshot["data_sources"]:
            source["project_connection_id"] = str(connection_id)
        for column in snapshot["columns"]:
            column["source_collation"] = "Latin1_General_CS_AS"
        role = "regional_analyst"
        snapshot["personas"] = [{"slug": "regional", "name": "Regional", "audience_roles": [role]}]
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("project.yaml", project_to_yaml({"slug": "source", "display_name": "Source"}))
            archive.writestr("models/sales.yaml", snapshot_to_yaml(snapshot))

        async def tenant_db(_tenant):
            yield session

        monkeypatch.setattr(api, "get_tenant_db", tenant_db)
        monkeypatch.setattr(api, "enforce_import_model_cap", AsyncMock())
        monkeypatch.setattr(api, "enforce_demo_source_locked", AsyncMock())
        user = CurrentUser(user_id="fixture", tenant_id="group8", email="importer@example.test",
                           role="tenant_admin", roles=["tenant_admin"])
        monkeypatch.setitem(app.dependency_overrides, api.require_tenant_admin, lambda: user)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/v1/projects/{project_id}/import/yaml",
                files={"file": ("sales.zip", data.getvalue(), "application/zip")},
                data={"connection_id": str(connection_id)},
            )
        assert response.status_code == 200, response.text
        assert any(
            warning["code"] == "model_import.destination_identity_missing"
            and warning["params"]["reference"] == role
            for warning in response.json()["warnings"]
        )
        persona = await session.scalar(select(Persona).where(Persona.slug == "regional"))
        assert persona.audience_roles == [role]
        assert set((await session.scalars(select(ModelColumn.source_collation))).all()) == {"__unknown__"}
        assert await session.scalar(select(ModelAlert.id).where(
            ModelAlert.model_id == persona.model_id, ModelAlert.category == "import",
            ModelAlert.detail.contains(role),
        ))
