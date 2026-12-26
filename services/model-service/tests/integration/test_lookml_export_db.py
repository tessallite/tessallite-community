"""LookML follows the published column bindings through source remediation."""
import asyncio
import io
import json
import zipfile
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text

from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import FactGroup, FactGroupTableBinding, Measure, ModelColumn, ModelTable, ModelVersion
from shared.lookml_export.emitter import emit_project
from shared.lookml_export.snapshot import load_snapshot
from shared.model_snapshot.project_serialiser import export_project
from shared.schema_drift.comparison import critical_columns_by_table, diff_schemas
from shared.schema_drift.remediation import apply_remediation
from src.api import lookml_export, versions
from tests.integration.test_model_table_alias_identity_db import _USER, _seed
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration, pytest.mark.asyncio,
              pytest.mark.skipif(not _DB_URL, reason="scratch PostgreSQL required")]


async def test_lookml_uses_deployed_bindings_after_source_removal(tmp_path):
    async with _isolated_schema() as (factory, schema):
        project_id, model_id, _, table_id = await _seed(factory)

        async def provider(_tenant):
            async with factory() as db:
                yield db

        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            await db.execute(text(f'CREATE TABLE "{schema}".orders_source (id integer, amount numeric)'))
            table = await db.get(ModelTable, table_id)
            table.physical_name = f"{schema}.orders_source"
            group = FactGroup(model_id=model_id, name="Orders", slug="orders")
            db.add(group)
            await db.flush()
            db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table_id))
            columns = {c.column_name: c for c in (await db.scalars(
                select(ModelColumn).where(ModelColumn.model_table_id == table_id)
            )).all()}
            for name, column in columns.items():
                db.add(Measure(model_id=model_id, name=f"total_{name}",
                               source_column_id=column.id, default_agg="sum"))
            await db.commit()

        with (
            patch.object(versions, "get_tenant_db", provider),
            patch("shared.model_snapshot.consistent_read.get_tenant_snapshot_session_factory",
                  AsyncMock(return_value=factory)),
            patch.object(versions, "git_target", AsyncMock(return_value=None)),
            patch.object(versions, "_validate_join_population_on_deploy", AsyncMock(return_value=[])),
            patch.object(versions, "_validate_fact_group_paths_on_deploy", AsyncMock(return_value=([], []))),
            patch.object(versions, "_evict_query_router_cache", AsyncMock()),
            patch.object(versions, "emit_webhook", AsyncMock()),
            patch.object(versions, "trigger_predictive_cold_start", AsyncMock()),
            patch.object(versions, "_kick_aggregate_rebuild"),
            patch("shared.config.resolver.get_setting", AsyncMock(return_value=0)),
        ):
            saved = await versions.create_version(project_id, model_id, versions.CreateVersionBody(), _USER)
            async with factory() as system_db:
                await versions.deploy_model(project_id, model_id,
                    versions.DeployBody(version_id=saved.id), _USER, system_db)
            if versions._background_tasks:
                await asyncio.gather(*list(versions._background_tasks))

        async with factory() as db:
            await acquire_model_definition_lock(db, model_id)
            original = (await db.get(ModelVersion, saved.id)).snapshot_json
            # Swap only the draft bindings. Remediation now invalidates the opposite measure.
            draft = {m.name: m for m in await db.scalars(select(Measure).where(Measure.model_id == model_id))}
            draft["total_id"].source_column_id, draft["total_amount"].source_column_id = (
                draft["total_amount"].source_column_id, draft["total_id"].source_column_id,
            )
            await db.flush()
            await db.execute(text(f'ALTER TABLE "{schema}".orders_source DROP COLUMN amount'))
            actual = dict((await db.execute(text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = :schema AND table_name = 'orders_source'"
            ), {"schema": schema})).all())
            critical = await critical_columns_by_table(model_id, db)
            events = diff_schemas(await db.get(ModelTable, table_id),
                                  {"id": "integer", "amount": "numeric"}, actual, critical[table_id])
            db.add_all(events)
            await db.flush()
            await apply_remediation(model_id, events, db)
            assert draft["total_id"].is_invalid and not draft["total_amount"].is_invalid
            await db.commit()

        async with factory() as db:
            bundle = await export_project(project_id, db, tenant_slug=_USER.tenant_id, sections=set())
        path = tmp_path / "project.json"
        path.write_text(json.dumps(bundle), encoding="utf-8")
        offline = load_snapshot(path, project=str(project_id), model=str(model_id))
        assert offline.snapshot == original
        with patch.object(versions, "get_tenant_db", provider):
            detail = await versions.get_version(project_id, model_id, saved.id, _USER)
        path.write_text(detail.model_dump_json(), encoding="utf-8")
        version = load_snapshot(path, project=str(project_id), model=str(model_id))
        archive_files = emit_project(offline, connection="gateway").files
        assert emit_project(version, connection="gateway").files == archive_files
        assert "measure: total_amount {" in archive_files["views/orders.view.lkml"]

        with patch.object(lookml_export, "get_tenant_db", provider):
            response = await lookml_export.export_model_lookml(
                project_id, model_id, lookml_export.LookMLExportRequest(connection="gateway"), _USER,
            )
            content = b"".join([chunk async for chunk in response.body_iterator])
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            view = archive.read("views/orders.view.lkml").decode()
            assert "measure: total_id {" in view
            assert "measure: total_amount {" not in view
            assert any("total_amount" in w and "removed" in w for w in json.loads(archive.read("warnings.json")))
        async with factory() as db:
            assert (await db.get(ModelVersion, saved.id)).snapshot_json == original
