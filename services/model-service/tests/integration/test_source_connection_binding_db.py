"""A source's connector type and connection binding, against real PostgreSQL.

Covers Bug-14599 (the connector type is the connection's), Bug-14602 (a
re-point that changes deployed reports is confirmed and audited), Bug-14795 and
Bug-13791 (a re-point and a password rotation measure the behaviour profile
again), Bug-14794 and Bug-18858 (import refuses a source rebound to another
connector type and keeps a storage-only connection's explicit mapping),
Bug-19244 (project import offers the mappings its complete preview needs),
Bug-18860 (a measurement overtaken by a newer edit still lets the update answer)
and Bug-14798 (null for a required source field is a validation error).

Skipped unless ``TESSALLITE_VERSIONING_DB_URL`` (or the importer-harness URL)
points at a reachable PostgreSQL.
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from shared.connection_behaviour import PROFILE_CONFIG_KEY, PROFILE_VERSION
from shared.db.models import (
    AuditEvent,
    DataSource,
    DataTarget,
    DownstreamAsset,
    Model,
    ModelTable,
    ModelVersion,
    Project,
    ProjectConnection,
)
from shared.model_snapshot.rehydrator import ModelImportError, import_model_snapshot
from shared.model_snapshot.serialiser import snapshot_model
from shared.schemas.domains.tenants_projects import ConnectionUpdate
from shared.schemas.pydantic_models import DataSourceCreate, DataSourceUpdate
from shared.security.credential_crypto import encrypt_json
from src.auth.middleware import CurrentUser

from tests.integration.test_versioning_consistency_db import (  # noqa: E402
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

pytestmark = [pytest.mark.integration]
_needs_db = pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")

_USER = CurrentUser(user_id="modeller@test", tenant_id="t", email="modeller@test", role="tenant_admin")


def _request():
    return MagicMock(headers={"authorization": "Bearer t"})


def _connection(project_id, connection_type, name):
    return ProjectConnection(
        id=uuid.uuid4(), project_id=project_id, display_name=name,
        connection_type=connection_type,
        encrypted_credentials=encrypt_json({"host": "h", "password": "old"}),
        config={"schema": "s"},
    )


def _route_sessions(monkeypatch, module, factory):
    async def _sessions(_tenant_id):
        async with factory() as session:
            yield session

    monkeypatch.setattr(module, "get_tenant_db", _sessions)
    monkeypatch.setattr(module, "enforce_demo_source_locked", AsyncMock())


@pytest.mark.asyncio
@_needs_db
async def test_source_type_follows_the_connection_and_a_live_repoint_is_confirmed(
    tenant_schema_pool, monkeypatch,
):
    import src.api.connections as connections_api
    import src.api.sources as sources_api

    measure = AsyncMock()
    monkeypatch.setattr(connections_api, "_measure_behaviour", measure)
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        _route_sessions(monkeypatch, sources_api, factory)
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            postgres = _connection(project_id, "postgresql", "Production")
            snowflake = _connection(project_id, "snowflake", "Test")
            db.add_all([postgres, snowflake])
            await db.commit()

        # A client cannot record another type: the server takes the connection's.
        created = await sources_api.create_source(
            project_id, model_id,
            DataSourceCreate.model_validate({
                "project_connection_id": postgres.id, "source_type": "bigquery",
                "display_name": "Sales",
            }),
            current_user=_USER, request=_request(),
        )
        assert created.source_type == "postgresql"

        # A stale stored copy is never shown: the list reads the connection.
        async with factory() as db:
            await db.execute(
                DataSource.__table__.update()
                .where(DataSource.id == created.id).values(source_type="bigquery")
            )
            await db.commit()
        listed = await sources_api.list_sources(project_id, model_id, current_user=_USER)
        assert [s.source_type for s in listed] == ["postgresql"]

        async with factory() as db:
            db.add(ModelTable(
                model_id=model_id, source_id=created.id, table_type="fact",
                physical_name="public.sales", alias="sales", display_name="Sales",
            ))
            await db.commit()

        # Nothing deployed reads the source: the re-point needs no confirmation,
        # records the new type, is audited and measures the new connection.
        measure.reset_mock()
        moved = await sources_api.update_source(
            project_id, model_id, created.id,
            DataSourceUpdate(project_connection_id=snowflake.id),
            current_user=_USER, request=_request(),
        )
        assert moved.source_type == "snowflake"
        assert [call.args[1].id for call in measure.await_args_list] == [snowflake.id]

        async with factory() as db:
            version_id = uuid.uuid4()
            db.add(ModelVersion(
                id=version_id, model_id=model_id, version_number=1,
                snapshot_json=await snapshot_model(model_id, db),
                created_by="fixture",
            ))
            (await db.get(Model, model_id)).deployed_version_id = version_id
            db.add(DownstreamAsset(model_id=model_id, asset_type="dashboard", asset_name="Revenue"))
            await db.commit()

        # Deployed: the re-point is refused until confirmed, and changes nothing.
        with pytest.raises(HTTPException) as refused:
            await sources_api.update_source(
                project_id, model_id, created.id,
                DataSourceUpdate(project_connection_id=postgres.id),
                current_user=_USER, request=_request(),
            )
        assert refused.value.status_code == 409
        assert refused.value.detail["code"] == "SOURCE_REPOINT_CONFIRMATION_REQUIRED"
        assert refused.value.detail["deployed_models"] == [{
            "model_id": str(model_id), "display_name": "M",
            "reports": [{"asset_type": "dashboard", "asset_name": "Revenue"}],
        }]
        token = refused.value.detail["confirmation_token"]
        async with factory() as db:
            row = await db.get(DataSource, created.id)
            assert (row.project_connection_id, row.source_type) == (snowflake.id, "snowflake")

        confirmed = await sources_api.update_source(
            project_id, model_id, created.id,
            DataSourceUpdate(
                project_connection_id=postgres.id,
                confirm_repoint=True,
                confirm_repoint_token=token,
            ),
            current_user=_USER, request=_request(),
        )
        assert confirmed.source_type == "postgresql"
        async with factory() as db:
            row = await db.get(DataSource, created.id)
            assert (row.project_connection_id, row.source_type) == (postgres.id, "postgresql")
            audits = (await db.execute(
                select(AuditEvent).where(AuditEvent.action == "source.repoint")
                .order_by(AuditEvent.timestamp)
            )).scalars().all()
        assert [(a.target_id, a.detail["after"]["project_connection_id"]) for a in audits] == [
            (created.id, str(snowflake.id)), (created.id, str(postgres.id)),
        ]
        assert audits[-1].detail["deployed_models"] == [str(model_id)]


@pytest.mark.asyncio
@_needs_db
@pytest.mark.parametrize("edit, measured", [
    ({"credentials": {"password": "rotated"}}, True),
    ({"display_name": "Renamed"}, False),
])
async def test_an_edit_that_clears_the_profile_measures_the_connection_again(
    tenant_schema_pool, monkeypatch, edit, measured,
):
    import src.api.connections as connections_api

    @asynccontextmanager
    async def _no_calendar_guard():
        yield None

    measure = AsyncMock()
    monkeypatch.setattr(connections_api, "_measure_behaviour", measure)
    monkeypatch.setattr(connections_api, "calendar_storage_guard_db", _no_calendar_guard)
    monkeypatch.setattr(connections_api.authority_fence, "lock_calendar_storage", AsyncMock())
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        _route_sessions(monkeypatch, connections_api, factory)
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            conn = _connection(project_id, "postgresql", "Production")
            conn.config = {"schema": "s", PROFILE_CONFIG_KEY: {
                "version": PROFILE_VERSION, "connection_type": "postgresql",
                "measured_at": "2026-12-01T10:00:00+00:00", "results": {},
            }}
            db.add(conn)
            await db.commit()

        await connections_api.update_connection(
            project_id, conn.id, ConnectionUpdate(**edit), current_user=_USER, request=_request(),
        )

        assert [call.args[1].id for call in measure.await_args_list] == ([conn.id] if measured else [])
        async with factory() as db:
            stored = (await db.get(ProjectConnection, conn.id)).config
        assert (PROFILE_CONFIG_KEY in stored) is not measured


@pytest.mark.asyncio
@_needs_db
@pytest.mark.parametrize("newer_edit", ["schema", "password"])
async def test_a_profile_measured_before_a_newer_edit_is_discarded_and_the_update_answers(
    tenant_schema_pool, monkeypatch, newer_edit,
):
    """A delayed probe cannot overwrite either a schema edit or a second rotation."""
    import src.api.connections as connections_api
    from shared.security.credential_crypto import decrypt_json

    @asynccontextmanager
    async def _no_calendar_guard():
        yield None

    monkeypatch.setattr(connections_api, "calendar_storage_guard_db", _no_calendar_guard)
    monkeypatch.setattr(connections_api.authority_fence, "lock_calendar_storage", AsyncMock())
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        _route_sessions(monkeypatch, connections_api, factory)
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            conn = _connection(project_id, "postgresql", "Production")
            db.add(conn)
            await db.commit()
            conn_id = conn.id

        probes = []

        async def _probe_while_another_admin_edits(kind, _payload, _bearer, timeout_s):
            probes.append(kind)
            if len(probes) > 1:
                raise RuntimeError("The newer probe failed")
            if newer_edit == "password":
                await connections_api.update_connection(
                    project_id, conn_id, ConnectionUpdate(credentials={"password": "latest"}),
                    current_user=_USER, request=_request(),
                )
            else:
                async with factory() as other:
                    row = await other.get(ProjectConnection, conn_id)
                    row.config = {**row.config, "schema": "reporting"}
                    await other.commit()
            return {"profile": {
                "version": PROFILE_VERSION, "connection_type": "postgresql",
                "measured_at": "2026-12-01T10:00:00+00:00", "results": {},
            }}

        monkeypatch.setattr(
            connections_api, "_connection_introspect_via_router", _probe_while_another_admin_edits,
        )
        response = await connections_api.update_connection(
            project_id, conn_id, ConnectionUpdate(credentials={"password": "rotated"}),
            current_user=_USER, request=_request(),
        )

        rotated = newer_edit == "password"
        assert probes == ["behaviour"] * (2 if rotated else 1)
        expected = {"schema": "s" if rotated else "reporting"}
        assert (response.id, response.config) == (conn_id, expected)
        async with factory() as db:
            stored = await db.get(ProjectConnection, conn_id)
            assert stored.config == expected
            assert decrypt_json(stored.encrypted_credentials)["password"] == (
                "latest" if rotated else "rotated"
            )


@pytest.mark.asyncio
@_needs_db
@pytest.mark.parametrize("spelling", ["canonical", "uppercase", "hex"])
async def test_import_refuses_a_source_rebound_to_another_connector_type(tenant_schema_pool, spelling):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            postgres = _connection(project_id, "postgresql", "Production")
            snowflake = _connection(project_id, "snowflake", "Warehouse")
            db.add_all([postgres, snowflake])
            await db.flush()
            db.add(DataSource(
                model_id=model_id, project_connection_id=postgres.id,
                source_type="postgresql", display_name="Sales", config={},
            ))
            await db.flush()
            snapshot = await snapshot_model(model_id, db)
            await db.commit()

        async with factory() as db:
            destination = {
                "canonical": str(snowflake.id),
                "uppercase": str(snowflake.id).upper(),
                "hex": snowflake.id.hex,
            }[spelling]
            with pytest.raises(ModelImportError) as refused:
                await import_model_snapshot(
                    snapshot, db, project_id=project_id, target_slug="copy",
                    target_display_name="Copy",
                    connection_mapping={str(postgres.id): destination},
                )
            assert await db.scalar(select(Model.id).where(
                Model.project_id == project_id, Model.slug == "copy",
            )) is None
        assert refused.value.status_code == 422
        assert "source 'Sales' is postgresql but the chosen connection is snowflake" in str(refused.value)


@pytest.mark.asyncio
@_needs_db
async def test_model_export_import_uses_the_connection_connector_authority(
    tenant_schema_pool, monkeypatch,
):
    from src.api import import_export, sources as sources_api

    monkeypatch.setattr(import_export, "enforce_import_model_cap", AsyncMock())
    monkeypatch.setattr(import_export, "trigger_model_refresh", AsyncMock())

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        _route_sessions(monkeypatch, sources_api, factory)

        async def _tenant_sessions(_tenant_id):
            async with factory() as session:
                yield session

        monkeypatch.setattr(import_export, "get_tenant_db", _tenant_sessions)

        @asynccontextmanager
        async def _read_session(_tenant_id):
            async with factory() as session:
                yield session

        monkeypatch.setattr(import_export, "consistent_read_session", _read_session)

        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            source_pg = _connection(project_id, "postgresql", "Production")
            db.add(source_pg)
            await db.flush()
            legacy_source = DataSource(
                model_id=model_id, project_connection_id=source_pg.id,
                source_type="bigquery", display_name="Sales", config={},
            )
            db.add(legacy_source)
            await db.flush()
            db.add_all([
                ModelTable(
                    model_id=model_id, source_id=legacy_source.id, table_type="dim_detail",
                    physical_name="public.sales", alias="sales", display_name="Sales",
                ),
                DataTarget(
                    model_id=model_id, project_connection_id=source_pg.id,
                    target_type="postgresql", display_name="Sales target", config={},
                ),
            ])
            await db.commit()
            source_id = legacy_source.id

        listed = await sources_api.list_sources(project_id, model_id, current_user=_USER)
        assert [s.source_type for s in listed] == ["postgresql"]

        exported = await import_export.export_model(project_id, model_id, _USER)
        snapshot_source = exported.bundle.snapshot["data_sources"][0]
        assert snapshot_source["source_type"] == "postgresql"
        assert len(exported.connections_required) == 1
        stub = exported.connections_required[0]
        assert (str(stub.id), stub.role, stub.connection_type) == (
            str(source_pg.id), "source", "postgresql",
        )

        async with factory() as db:
            destination_project_id = uuid.uuid4()
            db.add(Project(
                id=destination_project_id,
                slug=f"dest-{destination_project_id.hex[:8]}",
                display_name="Destination",
            ))
            dest_pg = _connection(destination_project_id, "postgresql", "Destination PG")
            dest_sf = _connection(destination_project_id, "snowflake", "Destination SF")
            db.add_all([dest_pg, dest_sf])
            await db.commit()
            dest_pg_id, dest_sf_id = dest_pg.id, dest_sf.id

        malformed = exported.bundle.model_copy(deep=True)
        malformed.snapshot["data_sources"] = 1
        for bundle, status, diagnostic in [
            (malformed, 400, "data_sources: expected a list of objects"),
            (exported.bundle, 422, "postgresql but the chosen connection is snowflake"),
        ]:
            with pytest.raises(HTTPException) as invalid:
                await import_export.import_model(
                    destination_project_id,
                    import_export.ImportRequest(
                        bundle=bundle, target_project_id=destination_project_id,
                        deploy_immediately=False,
                        connection_mapping={} if bundle is malformed else {str(source_pg.id): str(dest_sf_id)},
                        connections_required=[stub.model_copy(update={"connection_type": None})],
                    ),
                    current_user=_USER, system_db=AsyncMock(),
                )
            assert invalid.value.status_code == status
            assert diagnostic in str(invalid.value.detail)
            async with factory() as db:
                assert await db.scalar(select(Model.id).where(Model.project_id == destination_project_id)) is None

        # Simulate an older export whose snapshot still carried a stale copy,
        # while the authoritative connection record says PostgreSQL.
        legacy_bundle = exported.bundle.model_copy(deep=True)
        legacy_bundle.snapshot["data_sources"][0]["source_type"] = "bigquery"
        imported = await import_export.import_model(
            destination_project_id,
            import_export.ImportRequest(
                bundle=legacy_bundle,
                target_project_id=destination_project_id,
                target_slug="imported-sales",
                target_display_name="Imported Sales",
                connection_mapping={str(source_pg.id): dest_pg_id.hex},
                connections_required=exported.connections_required,
            ),
            current_user=_USER,
            system_db=AsyncMock(),
        )
        imported_sources = await sources_api.list_sources(
            destination_project_id, imported.model_id, current_user=_USER,
        )
        assert [(str(s.project_connection_id), s.source_type) for s in imported_sources] == [
            (str(dest_pg_id), "postgresql"),
        ]
        async with factory() as db:
            stored = (
                await db.execute(
                    select(DataSource).where(DataSource.model_id == imported.model_id)
                )
            ).scalar_one()
            assert (str(stored.project_connection_id), stored.source_type) == (
                str(dest_pg_id), "postgresql",
            )

        with pytest.raises(HTTPException) as refused:
            await import_export.import_model(
                destination_project_id,
                import_export.ImportRequest(
                    bundle=legacy_bundle,
                    target_project_id=destination_project_id,
                    target_slug="refused-sales",
                    target_display_name="Refused Sales",
                    connection_mapping={str(source_pg.id): str(dest_sf_id)},
                    connections_required=exported.connections_required,
                ),
                current_user=_USER,
                system_db=AsyncMock(),
            )
        assert refused.value.status_code == 422
        assert "postgresql" in str(refused.value.detail)
        assert "snowflake" in str(refused.value.detail)
        async with factory() as db:
            partial = (
                await db.execute(
                    select(Model).where(
                        Model.project_id == destination_project_id,
                        Model.slug == "refused-sales",
                    )
                )
            ).scalar_one_or_none()
            assert partial is None
            assert (await db.get(DataSource, source_id)).source_type == "bigquery"


@pytest.mark.asyncio
@_needs_db
@pytest.mark.parametrize("replace_project", [False, True])
async def test_import_keeps_the_checked_connector_until_commit(
    tenant_schema_pool, monkeypatch, replace_project,
):
    from shared.auth import authority_fence
    from shared.model_snapshot import project_rehydrator, rehydrator
    from shared.model_snapshot.project_serialiser import export_project

    monkeypatch.setattr(authority_fence, "acquire_authority_fence", AsyncMock())
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            model = await db.get(Model, model_id)
            model.slug = "sales_model"
            source = _connection(model.project_id, "postgresql", "Source")
            project_id = uuid.uuid4()
            db.add(Project(id=project_id, slug="destination", display_name="Destination"))
            target = _connection(project_id, "postgresql", "Destination PG")
            db.add_all([source, target])
            await db.flush()
            db.add(DataSource(
                model_id=model_id, project_connection_id=source.id,
                source_type="postgresql", display_name="Sales", config={},
            ))
            await db.commit()
            snapshot = await snapshot_model(model_id, db)
            bundle = await export_project(model.project_id, db, tenant_slug="t", sections={"connections"})
            mapping = {str(source.id): str(target.id)}

        async def run_import(session):
            if replace_project:
                await project_rehydrator.import_project(
                    bundle, session, mode="replace", project_slug_override="destination",
                    connection_mapping=mapping,
                )
            else:
                await import_model_snapshot(
                    snapshot, session, project_id=project_id, target_slug="sales_model",
                    target_display_name="Sales", connection_mapping=mapping,
                )

        async def edit(connector):
            async with factory() as editor:
                await editor.execute(text("SET LOCAL lock_timeout = '250ms'"))
                row = await editor.get(ProjectConnection, target.id)
                row.connection_type = connector
                await editor.commit()

        await edit("snowflake")
        error = project_rehydrator.ProjectImportError if replace_project else ModelImportError
        async with factory() as db:
            with pytest.raises(error, match="postgresql but the chosen connection is snowflake"):
                await run_import(db)
            assert await db.scalar(select(Model.id).where(Model.project_id == project_id)) is None
        await edit("postgresql")

        # Synchronize at the last boundary before the real source insert.
        owner = project_rehydrator if replace_project else rehydrator
        rehydrate = owner.rehydrate_into_live
        blocked = False

        async def edit_before_insert(*args, **kwargs):
            nonlocal blocked
            with pytest.raises(DBAPIError) as conflict:
                await edit("snowflake")
            assert conflict.value.orig.sqlstate == "55P03"
            blocked = True
            return await rehydrate(*args, **kwargs)

        monkeypatch.setattr(owner, "rehydrate_into_live", edit_before_insert)
        async with factory() as db:
            await run_import(db)
            assert blocked
            assert await db.scalar(select(DataSource.source_type).where(
                DataSource.project_connection_id == target.id,
            )) == "postgresql"
            await db.commit()
        await edit("snowflake")
        async with factory() as db:
            assert (await db.get(ProjectConnection, target.id)).connection_type == "snowflake"


@pytest.mark.asyncio
@_needs_db
async def test_project_import_uses_exported_connection_metadata_over_legacy_source_label(
    tenant_schema_pool, monkeypatch,
):
    from shared.auth import authority_fence
    from shared.model_snapshot.project_rehydrator import ProjectImportError, import_project, plan_project_import
    from shared.model_snapshot.project_serialiser import export_project

    monkeypatch.setattr(authority_fence, "acquire_authority_fence", AsyncMock())

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            model_id = await _seed_model(db)
            original_model = await db.get(Model, model_id)
            original_model.slug = "sales_model"
            source_project_id = original_model.project_id
            source_pg = _connection(source_project_id, "postgresql", "Source PG")
            db.add(source_pg)
            await db.flush()
            db.add(DataSource(
                model_id=model_id, project_connection_id=source_pg.id,
                source_type="postgresql", display_name="Sales", config={},
            ))
            # A connection used only as a storage target keeps an explicit
            # mapping to a connection of another connector.
            storage_sf = _connection(source_project_id, "snowflake", "Storage SF")
            db.add(storage_sf)
            await db.flush()
            db.add(DataTarget(
                model_id=model_id, project_connection_id=storage_sf.id,
                target_type="snowflake", display_name="Storage", config={},
            ))
            await db.commit()
            source_pg_id = source_pg.id
            storage_sf_id = storage_sf.id
            bundle = await export_project(
                source_project_id, db, tenant_slug="t", sections={"connections"},
            )

            historical = await snapshot_model(model_id, db)
            historical["data_sources"][0].update(
                project_connection_id=str(storage_sf_id), source_type="snowflake",
            )
            version = {
                "id": str(uuid.uuid4()), "version_number": 1, "created_by": "fixture",
                "snapshot_json": {k: v for k, v in historical.items() if k != "schema_version"},
            }
            bundle["models"][0]["model_versions"] = [version]

            # Older bundle: authoritative connection record says PostgreSQL,
            # snapshot source copy carries a generic legacy label.
            bundle["models"][0]["data_sources"][0]["source_type"] = "import_placeholder"

            dest_project_id = uuid.uuid4()
            dest_slug = f"dest-{dest_project_id.hex[:8]}"
            db.add(Project(
                id=dest_project_id,
                slug=dest_slug,
                display_name="Destination",
            ))
            dest_pg = _connection(dest_project_id, "postgresql", "Destination PG")
            db.add(dest_pg)
            await db.flush()
            mapping = {str(source_pg_id): str(dest_pg.id), str(storage_sf_id): str(dest_pg.id)}
            options = dict(mode="replace", project_slug_override=dest_slug, connection_mapping=mapping)
            plan = await plan_project_import(bundle, db, **options)
            assert {a["export_connection_id"]: (a["is_source"], a["action"])
                    for a in plan["connection_actions"]} == {
                str(source_pg_id): (True, "use_mapping"),
                str(storage_sf_id): (False, "use_mapping"),
            }
            result = await import_project(bundle, db, **options)
            imported_model_id = uuid.UUID(result["id_map"]["models"][str(model_id)])
            imported_source = (
                await db.execute(
                    select(DataSource).where(DataSource.model_id == imported_model_id)
                )
            ).scalar_one()
            assert (str(imported_source.project_connection_id), imported_source.source_type) == (
                str(dest_pg.id), "postgresql",
            )
            imported_target = (
                await db.execute(
                    select(DataTarget).where(DataTarget.model_id == imported_model_id)
                )
            ).scalar_one()
            assert str(imported_target.project_connection_id) == str(dest_pg.id)
            imported_version = (await db.execute(select(ModelVersion).where(
                ModelVersion.model_id == imported_model_id, ModelVersion.version_number == 1,
            ))).scalar_one()
            assert imported_version.snapshot_unavailable and imported_version.snapshot_json == {}
            await db.rollback()

            # Replace in place so that a selected destination is also an export
            # key. Both the live model and its history must map each ID once.
            storage_pg = _connection(source_project_id, "postgresql", "Storage PG")
            db.add(storage_pg)
            target = await db.scalar(select(DataTarget).where(DataTarget.model_id == model_id))
            target.project_connection_id = storage_pg.id
            target.target_type = "postgresql"
            await db.commit()
            same_slug = (await db.get(Project, source_project_id)).slug
            overlap = await export_project(
                source_project_id, db, tenant_slug="t", sections={"connections"},
            )
            overlap["models"][0]["model_versions"] = [
                {**version, "snapshot_json": await snapshot_model(model_id, db)},
            ]
            a, b, c = map(str, (source_pg_id, storage_pg.id, storage_sf_id))
            for bindings in ({a: b, b: c, c: c}, {c: c, b: a, a: b}):
                replace = dict(mode="replace", project_slug_override=same_slug, connection_mapping=bindings)
                plan = await plan_project_import(overlap, db, **replace)
                assert {item["export_connection_id"]: item["target_connection_id"]
                        for item in plan["connection_actions"] if item["action"] == "use_mapping"} == bindings
                result = await import_project(overlap, db, **replace)
                new_id = uuid.UUID(result["id_map"]["models"][str(model_id)])
                source = await db.scalar(select(DataSource).where(DataSource.model_id == new_id))
                assert (str(source.project_connection_id), source.source_type) == (b, "postgresql")
                target = await db.scalar(select(DataTarget).where(DataTarget.model_id == new_id))
                assert str(target.project_connection_id) == bindings[b]
                saved = await db.scalar(select(ModelVersion).where(
                    ModelVersion.model_id == new_id, ModelVersion.version_number == 1,
                ))
                assert not saved.snapshot_unavailable
                assert saved.snapshot_json["data_sources"][0]["project_connection_id"] == b
                assert saved.snapshot_json["data_targets"][0]["project_connection_id"] == bindings[b]
                await db.rollback()

            # Incompatible destination: authoritative PostgreSQL record must
            # refuse a legacy generic snapshot label mapped to Snowflake.
            bad_project_id = uuid.uuid4()
            bad_slug = f"bad-{bad_project_id.hex[:8]}"
            db.add(Project(
                id=bad_project_id,
                slug=bad_slug,
                display_name="Bad Destination",
            ))
            bad_sf = _connection(bad_project_id, "snowflake", "Destination SF")
            good_pg = _connection(bad_project_id, "postgresql", "Destination PG")
            db.add_all([bad_sf, good_pg])
            await db.commit()
            pg, sf = str(good_pg.id), str(bad_sf.id)
            options["project_slug_override"] = bad_slug
            version["snapshot_json"] = historical
            mapping.update({str(source_pg_id): pg, str(storage_sf_id): sf})
            plan = await plan_project_import(bundle, db, **options)
            assert {a["export_connection_id"] for a in plan["connection_actions"] if a["is_source"]} == set(mapping)
            for destination in (sf, pg):
                # Both to SF conflicts with the current source, both to PG with history.
                mapping.update(dict.fromkeys(mapping, destination))
                with pytest.raises(ProjectImportError) as preview:
                    await plan_project_import(bundle, db, **options)
                assert not (db.new or db.dirty or db.deleted)
                assert (await db.get(Project, bad_project_id)).display_name == "Bad Destination"
                with pytest.raises(ProjectImportError) as refused:
                    await import_project(bundle, db, **options)
                assert str(preview.value) == str(refused.value)
                assert "postgresql" in str(refused.value)
                assert "snowflake" in str(refused.value)
                await db.rollback()
            async with factory() as check:
                assert await check.get(Project, bad_project_id) is not None
                assert (
                    await check.execute(
                        select(Model).where(Model.project_id == bad_project_id)
                    )
                ).scalars().all() == []


@pytest.mark.asyncio
@_needs_db
@pytest.mark.parametrize("credentials", [False, True], ids=["credentialless", "credential-bearing"])
async def test_project_import_offers_a_mapping_before_the_complete_preview(
    tenant_schema_pool, monkeypatch, credentials,
):
    """Bug-19244: the connection planner offers the destination an unmatched
    source needs without a passphrase; the complete preview still refuses an
    unmapped credentialless source and a missing passphrase, keeps nothing, and
    the confirmed import binds the chosen connection."""
    from shared.auth import authority_fence
    from shared.model_snapshot.credential_envelope import build_envelope
    from shared.model_snapshot.project_serialiser import export_project
    from shared.security.credential_crypto import get_credential_fernet
    from src.api import project_import_export as api

    monkeypatch.setattr(authority_fence, "acquire_authority_fence", AsyncMock())
    monkeypatch.setattr(api, "enforce_import_model_cap", AsyncMock())
    monkeypatch.setattr(api, "trigger_predictive_cold_start", AsyncMock())
    monkeypatch.setattr(api, "attempt_scheduled_physical_cleanup", AsyncMock())

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        _route_sessions(monkeypatch, api, factory)
        async with factory() as db:
            model_id = await _seed_model(db)
            source_model = await db.get(Model, model_id)
            source_model.slug = "sales_model"
            source_project_id = source_model.project_id
            production = _connection(source_project_id, "postgresql", "Sales production")
            db.add(production)
            await db.flush()
            db.add(DataSource(
                model_id=model_id, project_connection_id=production.id,
                source_type="postgresql", display_name="Sales", config={},
            ))
            dest_id = uuid.uuid4()
            dest_slug = f"dest-{dest_id.hex[:8]}"
            db.add(Project(id=dest_id, slug=dest_slug, display_name="Destination"))
            await db.flush()
            staging = _connection(dest_id, "postgresql", "Sales staging")
            db.add(staging)
            await db.commit()
            production_id, staging_id = str(production.id), str(staging.id)
            passphrase_fernet = envelope = None
            if credentials:
                passphrase_fernet, envelope = build_envelope("export passphrase")
            bundle = await export_project(
                source_project_id, db, tenant_slug="t", sections={"connections"},
                include_credentials=credentials, system_fernet=get_credential_fernet(),
                passphrase_fernet=passphrase_fernet,
            )
            if envelope:
                bundle["credentials_envelope"] = envelope

        planned = await api.plan_project_import_connections_endpoint(
            body=api.ProjectImportConnectionPlanRequest(
                bundle=bundle, mode="replace", project_slug=dest_slug,
            ),
            current_user=_USER, _=None,
        )
        assert [
            (a.export_connection_id, a.is_source, a.action, a.target_connection_id)
            for a in planned.connection_actions
        ] == [(
            production_id, True,
            "create_from_credentials" if credentials else "requires_mapping", None,
        )]

        mapping = {production_id: staging_id}
        secret = {"passphrase": "export passphrase"} if credentials else {}

        def request(**fields):
            return api.ProjectImportRequest(**{
                "bundle": bundle, "mode": "replace", "project_slug": dest_slug,
                "dry_run": True, **fields,
            })

        async def call(body):
            return await api.import_project_endpoint(body=body, current_user=_USER, _=None)

        with pytest.raises(HTTPException) as refused:
            await call(request(connection_mapping=mapping) if credentials else request())
        if credentials:
            assert refused.value.status_code == 400
            assert "passphrase is required" in refused.value.detail
        else:
            assert refused.value.status_code == 422
            assert f"connection_mapping entry for id={production_id}" in refused.value.detail

        preview = await call(request(connection_mapping=mapping, **secret))
        assert preview.dry_run is True
        assert [(a["export_connection_id"], a["action"], a["target_connection_id"])
                for a in preview.plan["connection_actions"]] == [(production_id, "use_mapping", staging_id)]
        async with factory() as check:
            assert (await check.execute(
                select(Model.id).where(Model.project_id == dest_id)
            )).scalars().all() == []

        result = await call(request(connection_mapping=mapping, dry_run=False, **secret))
        imported_model_id = uuid.UUID(result.id_map["models"][str(model_id)])
        async with factory() as check:
            imported = (await check.execute(
                select(DataSource).where(DataSource.model_id == imported_model_id)
            )).scalar_one()
            assert str(imported.project_connection_id) == staging_id
            assert (await check.execute(
                select(ProjectConnection.id).where(ProjectConnection.project_id == dest_id)
            )).scalars().all() == [staging.id]


@pytest.mark.asyncio
@_needs_db
async def test_repoint_impact_ignores_a_draft_only_source(
    tenant_schema_pool, monkeypatch,
):
    import src.api.connections as connections_api
    import src.api.sources as sources_api

    monkeypatch.setattr(connections_api, "_measure_behaviour", AsyncMock())
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        _route_sessions(monkeypatch, sources_api, factory)
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            conn_a = _connection(project_id, "postgresql", "A")
            conn_b = _connection(project_id, "postgresql", "B")
            conn_c = _connection(project_id, "postgresql", "C")
            db.add_all([conn_a, conn_b, conn_c])
            await db.flush()
            source_a = DataSource(
                model_id=model_id, project_connection_id=conn_a.id,
                source_type="postgresql", display_name="A", config={},
            )
            source_b = DataSource(
                model_id=model_id, project_connection_id=conn_b.id,
                source_type="postgresql", display_name="B", config={},
            )
            db.add_all([source_a, source_b])
            await db.flush()
            db.add(ModelTable(
                model_id=model_id, source_id=source_a.id, table_type="fact",
                physical_name="public.a", alias="a", display_name="A",
            ))
            await db.flush()
            version = ModelVersion(
                id=uuid.uuid4(), model_id=model_id, version_number=1,
                snapshot_json=await snapshot_model(model_id, db),
                created_by="fixture",
            )
            db.add(version)
            (await db.get(Model, model_id)).deployed_version_id = version.id
            db.add(DownstreamAsset(
                model_id=model_id, asset_type="dashboard", asset_name="Revenue",
            ))
            await db.commit()
            # Source B and its table exist only in the draft after deployment.
            db.add(ModelTable(
                model_id=model_id, source_id=source_b.id, table_type="dim_detail",
                physical_name="public.b", alias="b", display_name="B",
            ))
            await db.commit()
            source_b_id = source_b.id

        moved = await sources_api.update_source(
            project_id, model_id, source_b_id,
            DataSourceUpdate(project_connection_id=conn_c.id),
            current_user=_USER, request=_request(),
        )
        assert moved.source_type == "postgresql"
        async with factory() as db:
            audits = (
                await db.execute(
                    select(AuditEvent)
                    .where(AuditEvent.action == "source.repoint")
                    .order_by(AuditEvent.timestamp)
                )
            ).scalars().all()
        assert audits[-1].detail["deployed_models"] == []


@pytest.mark.asyncio
@_needs_db
async def test_repoint_impact_follows_the_deployed_borrowing_snapshot(
    tenant_schema_pool, monkeypatch,
):
    import src.api.connections as connections_api
    import src.api.sources as sources_api

    monkeypatch.setattr(connections_api, "_measure_behaviour", AsyncMock())
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        _route_sessions(monkeypatch, sources_api, factory)
        async with factory() as db:
            owner_model_id = await _seed_model(db)
            project_id = (await db.get(Model, owner_model_id)).project_id
            borrowing_model = Model(
                id=uuid.uuid4(), project_id=project_id,
                slug=f"borrow-{uuid.uuid4().hex[:8]}", display_name="Borrower",
                seed=uuid.uuid4().hex,
            )
            other_project_id = uuid.uuid4()
            other_project = Project(
                id=other_project_id,
                slug=f"other-{other_project_id.hex[:8]}",
                display_name="Other",
            )
            other_model = Model(
                id=uuid.uuid4(), project_id=other_project_id,
                slug=f"other-model-{uuid.uuid4().hex[:8]}",
                display_name="Other Model", seed=uuid.uuid4().hex,
            )
            db.add_all([borrowing_model, other_project, other_model])
            await db.flush()
            owner_conn = _connection(project_id, "postgresql", "Owner")
            target_conn = _connection(project_id, "postgresql", "Target")
            draft_conn = _connection(project_id, "postgresql", "Draft")
            other_conn = _connection(other_project_id, "postgresql", "Other")
            db.add_all([owner_conn, target_conn, draft_conn, other_conn])
            await db.flush()
            shared_source = DataSource(
                model_id=owner_model_id, project_connection_id=owner_conn.id,
                source_type="postgresql", display_name="Shared", config={},
            )
            draft_source = DataSource(
                model_id=borrowing_model.id, project_connection_id=draft_conn.id,
                source_type="postgresql", display_name="Draft", config={},
            )
            db.add_all([shared_source, draft_source])
            await db.flush()
            owner_table = ModelTable(
                model_id=owner_model_id, source_id=shared_source.id,
                table_type="fact", physical_name="public.owner",
                alias="owner_fact", display_name="Owner",
            )
            borrowing_table = ModelTable(
                model_id=borrowing_model.id, source_id=shared_source.id,
                table_type="dim_detail", physical_name="public.borrowed",
                alias="borrowed", display_name="Borrowed",
            )
            db.add_all([
                owner_table, borrowing_table,
                ModelTable(
                    model_id=other_model.id, source_id=shared_source.id,
                    table_type="dim_detail", physical_name="public.other",
                    alias="other", display_name="Other",
                ),
            ])
            await db.flush()
            owner_version = ModelVersion(
                id=uuid.uuid4(), model_id=owner_model_id, version_number=1,
                snapshot_json=await snapshot_model(owner_model_id, db),
                created_by="fixture",
            )
            borrowing_version = ModelVersion(
                id=uuid.uuid4(), model_id=borrowing_model.id, version_number=1,
                snapshot_json=await snapshot_model(borrowing_model.id, db),
                created_by="fixture",
            )
            other_version = ModelVersion(
                id=uuid.uuid4(), model_id=other_model.id, version_number=1,
                snapshot_json=await snapshot_model(other_model.id, db),
                created_by="fixture",
            )
            db.add_all([owner_version, borrowing_version, other_version])
            (await db.get(Model, owner_model_id)).deployed_version_id = owner_version.id
            (await db.get(Model, borrowing_model.id)).deployed_version_id = borrowing_version.id
            (await db.get(Model, other_model.id)).deployed_version_id = other_version.id
            db.add(DownstreamAsset(
                model_id=borrowing_model.id, asset_type="dashboard",
                asset_name="Borrowed Report",
            ))
            await db.commit()
            shared_source_id = shared_source.id
            borrowing_table_id = borrowing_table.id
            borrowing_model_id = borrowing_model.id

        # Alter the borrowing model's draft without deploying it.
        async with factory() as db:
            table = await db.get(ModelTable, borrowing_table_id)
            table.source_id = draft_source_id = (
                await db.execute(
                    select(DataSource.id).where(DataSource.model_id == borrowing_model_id)
                )
            ).scalar_one()
            await db.commit()

        with pytest.raises(HTTPException) as refused:
            await sources_api.update_source(
                project_id, owner_model_id, shared_source_id,
                DataSourceUpdate(project_connection_id=target_conn.id),
                current_user=_USER, request=_request(),
            )
        assert refused.value.status_code == 409
        listed = {m["model_id"]: m for m in refused.value.detail["deployed_models"]}
        assert set(listed) == {str(owner_model_id), str(borrowing_model_id)}
        assert listed[str(borrowing_model_id)]["reports"] == [{
            "asset_type": "dashboard", "asset_name": "Borrowed Report",
        }]

        # Deploy the altered borrowing model: its old source dependency is gone.
        async with factory() as db:
            new_version = ModelVersion(
                id=uuid.uuid4(), model_id=borrowing_model_id, version_number=2,
                snapshot_json=await snapshot_model(borrowing_model_id, db),
                created_by="fixture",
            )
            db.add(new_version)
            (await db.get(Model, borrowing_model_id)).deployed_version_id = new_version.id
            await db.commit()

        with pytest.raises(HTTPException) as refused_again:
            await sources_api.update_source(
                project_id, owner_model_id, shared_source_id,
                DataSourceUpdate(project_connection_id=target_conn.id),
                current_user=_USER, request=_request(),
            )
        assert [m["model_id"] for m in refused_again.value.detail["deployed_models"]] == [
            str(owner_model_id),
        ]
        confirmed = await sources_api.update_source(
            project_id, owner_model_id, shared_source_id,
            DataSourceUpdate(
                project_connection_id=target_conn.id,
                confirm_repoint=True,
                confirm_repoint_token=refused_again.value.detail["confirmation_token"],
            ),
            current_user=_USER, request=_request(),
        )
        assert confirmed.source_type == "postgresql"
        async with factory() as db:
            audit = (
                await db.execute(
                    select(AuditEvent)
                    .where(AuditEvent.action == "source.repoint")
                    .order_by(AuditEvent.timestamp)
                )
            ).scalars().all()[-1]
        assert audit.detail["deployed_models"] == [str(owner_model_id)]


@pytest.mark.asyncio
@_needs_db
async def test_repoint_confirmation_binds_the_operation_and_current_impact(
    tenant_schema_pool, monkeypatch,
):
    import src.api.connections as connections_api
    import src.api.sources as sources_api

    monkeypatch.setattr(connections_api, "_measure_behaviour", AsyncMock())
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        _route_sessions(monkeypatch, sources_api, factory)
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = (await db.get(Model, model_id)).project_id
            conn_one = _connection(project_id, "postgresql", "One")
            conn_two = _connection(project_id, "postgresql", "Two")
            db.add_all([conn_one, conn_two])
            await db.flush()
            source = DataSource(
                model_id=model_id, project_connection_id=conn_one.id,
                source_type="postgresql", display_name="Sales", config={},
            )
            db.add(source)
            await db.flush()
            db.add(ModelTable(
                model_id=model_id, source_id=source.id, table_type="fact",
                physical_name="public.sales", alias="sales", display_name="Sales",
            ))
            await db.flush()
            version = ModelVersion(
                id=uuid.uuid4(), model_id=model_id, version_number=1,
                snapshot_json=await snapshot_model(model_id, db),
                created_by="fixture",
            )
            db.add(version)
            (await db.get(Model, model_id)).deployed_version_id = version.id
            await db.commit()
            source_id = source.id

        with pytest.raises(HTTPException) as first:
            await sources_api.update_source(
                project_id, model_id, source_id,
                DataSourceUpdate(project_connection_id=conn_two.id),
                current_user=_USER, request=_request(),
            )
        first_token = first.value.detail["confirmation_token"]
        assert [m["model_id"] for m in first.value.detail["deployed_models"]] == [
            str(model_id),
        ]

        with pytest.raises(HTTPException) as malformed:
            await sources_api.update_source(
                project_id, model_id, source_id,
                DataSourceUpdate(
                    project_connection_id=conn_two.id, confirm_repoint=True,
                    confirm_repoint_token="é" + first_token[1:],
                ),
                current_user=_USER, request=_request(),
            )
        assert malformed.value.status_code == 409
        async with factory() as db:
            assert (await db.get(DataSource, source_id)).project_connection_id == conn_one.id
            assert await db.scalar(select(AuditEvent).where(AuditEvent.action == "source.repoint")) is None

        # The same impact list with a changed operation still needs fresh confirmation.
        with pytest.raises(HTTPException) as changed_operation:
            await sources_api.update_source(
                project_id, model_id, source_id,
                DataSourceUpdate(
                    project_connection_id=conn_two.id,
                    display_name="Renamed",
                    confirm_repoint=True,
                    confirm_repoint_token=first_token,
                ),
                current_user=_USER, request=_request(),
            )
        assert changed_operation.value.status_code == 409
        assert changed_operation.value.detail["confirmation_token"] != first_token

        # A second deployed model starts reading the source before the retry.
        async with factory() as db:
            second_model = Model(
                id=uuid.uuid4(), project_id=project_id,
                slug=f"second-{uuid.uuid4().hex[:8]}", display_name="Second",
                seed=uuid.uuid4().hex,
            )
            db.add(second_model)
            await db.flush()
            db.add(ModelTable(
                model_id=second_model.id, source_id=source_id,
                table_type="dim_detail", physical_name="public.second",
                alias="second", display_name="Second",
            ))
            await db.flush()
            second_version = ModelVersion(
                id=uuid.uuid4(), model_id=second_model.id, version_number=1,
                snapshot_json=await snapshot_model(second_model.id, db),
                created_by="fixture",
            )
            db.add(second_version)
            second_model.deployed_version_id = second_version.id
            await db.commit()
            second_model_id = second_model.id

        with pytest.raises(HTTPException) as changed_impact:
            await sources_api.update_source(
                project_id, model_id, source_id,
                DataSourceUpdate(
                    project_connection_id=conn_two.id,
                    confirm_repoint=True,
                    confirm_repoint_token=first_token,
                ),
                current_user=_USER, request=_request(),
            )
        assert changed_impact.value.status_code == 409
        second_token = changed_impact.value.detail["confirmation_token"]
        assert second_token != first_token
        assert {
            m["model_id"] for m in changed_impact.value.detail["deployed_models"]
        } == {str(model_id), str(second_model_id)}
        async with factory() as db:
            assert (await db.get(DataSource, source_id)).project_connection_id == conn_one.id

        confirmed = await sources_api.update_source(
            project_id, model_id, source_id,
            DataSourceUpdate(
                project_connection_id=conn_two.id,
                confirm_repoint=True,
                confirm_repoint_token=second_token,
            ),
            current_user=_USER, request=_request(),
        )
        assert confirmed.source_type == "postgresql"
        async with factory() as db:
            row = await db.get(DataSource, source_id)
            assert row.project_connection_id == conn_two.id
            audit = (
                await db.execute(
                    select(AuditEvent)
                    .where(AuditEvent.action == "source.repoint")
                    .order_by(AuditEvent.timestamp)
                )
            ).scalar_one()
        assert set(audit.detail["deployed_models"]) == {
            str(model_id), str(second_model_id),
        }


@pytest.mark.parametrize("field", ["display_name", "project_connection_id", "config"])
def test_a_source_edit_that_sends_null_for_a_required_field_is_a_validation_error(field):
    with pytest.raises(ValidationError, match=f"{field} cannot be null"):
        DataSourceUpdate.model_validate({field: None})
    assert DataSourceUpdate.model_validate({"default_schema": None}).default_schema is None
