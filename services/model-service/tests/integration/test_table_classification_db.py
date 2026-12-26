"""Classification is one model-locked transaction, including guarded field deletes."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from shared.db.models import (
    AggregateColumn, AggregateDefinition, DataTarget, DataSource, Dimension,
    FactGroup, FactGroupTableBinding, HierarchyDefinition, HierarchyLevel, KPI,
    Measure, Model, ModelColumn, ModelParameter, ModelTable, ModelVersion,
    Persona, RowSecurityRule, TenantSetting, UserDefinedAttribute, UserDefinedAttributeColumnRef, UserAccessBinding,
)
from shared.db.model_lock import acquire_model_definition_lock
from shared.model_snapshot import consistent_read
from shared.model_snapshot.serialiser import snapshot_model
from shared.semantic.parameter_values import coerce_parameter_value
from src.api import dimensions, hierarchies, measures, personas, tables, validation, versions
from src.dependencies.loader import ModelDependencyLoader
from tests.integration.test_cascade_delete_model_lock_db import _seed_project
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")]


async def _seed(db):
    project_id, connection_id = await _seed_project(db)
    db.add(UserAccessBinding(project_id=project_id, user_identity="user@example.com", role="modeler"))
    model = Model(project_id=project_id, slug=f"classify-{uuid.uuid4().hex[:8]}", display_name="Classification", seed=uuid.uuid4().hex)
    db.add(model)
    await db.flush()
    source = DataSource(model_id=model.id, project_connection_id=connection_id, source_type="postgresql", display_name="Source", config={})
    db.add(source)
    await db.flush()
    table = ModelTable(model_id=model.id, source_id=source.id, physical_name="classification_source", alias="classification_source", display_name="Source", table_type="fact")
    db.add(table)
    await db.flush()
    columns = [ModelColumn(model_table_id=table.id, column_name=name, data_type=kind) for name, kind in [("amount", "numeric"), ("other", "numeric"), ("business_date", "date")]]
    db.add_all(columns)
    await db.flush()
    measure = Measure(model_id=model.id, name="amount", source_column_id=columns[0].id, data_type="numeric", default_agg="sum")
    uda = UserDefinedAttribute(model_id=model.id, table_id=table.id, name="double_amount", expression="amount * 2", output_data_type="numeric", validated=True)
    db.add_all([measure, uda])
    await db.flush()
    uda_measure = Measure(model_id=model.id, name="double_amount", user_defined_attribute_id=uda.id, data_type="numeric", default_agg="sum")
    db.add(uda_measure)
    await db.commit()
    return project_id, model.id, source.id, table.id, [col.id for col in columns], measure.id, uda.id, uda_measure.id


def _patch_sessions(monkeypatch, factory):
    async def tenant_db(_tenant):
        async with factory() as db:
            db.info["tenant_id"] = "test-tenant"
            try:
                yield db
            except BaseException:
                await db.rollback()
                raise
    for module in (tables, measures, dimensions, hierarchies):
        monkeypatch.setattr(module, "get_tenant_db", tenant_db)
    monkeypatch.setattr("src.auth.rbac.get_tenant_db", tenant_db)
    # Restore the real lock suppressed only by the parent unit fixture.
    for module in (tables, measures, dimensions, hierarchies):
        monkeypatch.setattr(module, "acquire_model_definition_lock", acquire_model_definition_lock)


def _patch_publication(monkeypatch, factory):
    _patch_sessions(monkeypatch, factory)
    for module in (versions, personas):
        monkeypatch.setattr(module, "get_tenant_db", tables.get_tenant_db)
        monkeypatch.setattr(module, "acquire_model_definition_lock", acquire_model_definition_lock)

    @asynccontextmanager
    async def snapshot_session(_tenant_id):
        async with factory() as db:
            await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            yield db

    monkeypatch.setattr(consistent_read, "consistent_read_session", snapshot_session)
    monkeypatch.setattr(versions.authority_fence, "acquire_authority_fence", AsyncMock())
    monkeypatch.setattr(versions, "_validate_join_population_on_deploy", AsyncMock(return_value=[]))
    monkeypatch.setattr(versions, "_validate_fact_group_paths_on_deploy", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(versions, "git_target", AsyncMock(return_value=None))
    monkeypatch.setattr(versions, "_evict_query_router_cache", AsyncMock())
    monkeypatch.setattr(versions, "emit_webhook", AsyncMock())
    monkeypatch.setattr(versions, "trigger_predictive_cold_start", AsyncMock())
    monkeypatch.setattr(versions, "_kick_aggregate_rebuild", lambda *_args: None)
    monkeypatch.setattr(personas, "emit_webhook", AsyncMock())


def _change(attribute_id, role, name=None, source="physical_column"):
    return dict(attribute_id=str(attribute_id), attribute_source=source, role=role, name=name)


def _classification_analysis_for_persona(result, dimension_id, persona_id, persona_name):
    assert result.status_code == 409, result.text
    detail = result.json()["detail"]
    assert detail["code"] == "IMPACT_ACKNOWLEDGEMENT_REQUIRED", detail
    report = detail["impact"]
    assert report["target"]["object_type"] == "dimension"
    assert report["target"]["object_id"] == str(dimension_id)
    (persona_impact,) = (
        impact for impact in report["impacts"] if impact["object"]["object_type"] == "persona"
    )
    assert persona_impact["object"]["object_id"] == str(persona_id)
    assert persona_impact["object"]["display_name"] == persona_name
    assert report["path_node_labels"][persona_impact["impact_id"]] == persona_name
    assert any(
        edge["source_field"] == "default_filters"
        for path in persona_impact["paths"] for edge in path["edges"]
    )
    return report["analysis_id"]


@pytest.mark.asyncio
async def test_dimension_edits_preserve_persona_defaults(client, monkeypatch, tenant_schema_pool):
    """Keep default filters attached to their dimensions across draft edits."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, source, table, columns, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model)
            source_row = await db.get(DataSource, source)
            target = DataTarget(
                model_id=model, project_connection_id=source_row.project_connection_id,
                target_type="postgresql", display_name="Target", config={},
            )
            region = Dimension(model_id=model, name="region", source_column_id=columns[1])
            param = ModelParameter(model_id=model, name="@year", param_type="number", default_value=2024)
            db.add_all([target, region, param])
            await db.commit()
            target_id, region_id = target.id, region.id
        _patch_sessions(monkeypatch, factory)
        path = f"/api/v1/projects/{project}/models/{model}"
        generated = await client.post(f"{path}/hierarchies/generate-date", json={
            "name": "Business date",
            "template": "y_m_d",
            "source_attribute_id": str(columns[2]),
            "source_attribute_source": "physical_column",
        })
        assert generated.status_code == 201, generated.text
        hierarchy = generated.json()["hierarchy"]
        year_level = next(level for level in hierarchy["levels"] if level["time_unit"] == "year")
        async with factory() as db:
            await acquire_model_definition_lock(db, model)
            year = (await db.execute(select(Dimension).where(
                Dimension.model_id == model,
                Dimension.user_defined_attribute_id == uuid.UUID(year_level["key_attribute"]["id"]),
            ))).scalar_one()
            unrelated = HierarchyDefinition(model_id=model, name="Unrelated", type="explicit")
            db.add(unrelated)
            await db.flush()
            db.add(HierarchyLevel(
                hierarchy_id=unrelated.id, name=year.name, ordinal=0,
                key_attribute_id=columns[1], key_attribute_source="physical_column",
            ))
            persona = Persona(
                model_id=model, name="Year reader", slug="year_reader",
                default_filters={str(year.id): 2025, str(region_id): ["EMEA", "APAC"], "@year": 2024},
            )
            aggregate = AggregateDefinition(
                model_id=model, target_id=target_id, physical_table_name="year_summary",
                status="fresh", grain=[year.name, "region"], grain_physical_cols=[year.name, "region"],
            )
            db.add_all([persona, aggregate])
            await db.commit()
            year_id, year_name, persona_id, aggregate_id = (
                year.id, year.name, persona.id, aggregate.id,
            )

        # Aggregate grain follows the new name while the persona follows the ID.
        single = await client.patch(f"{path}/dimensions/{year_id}", json={"name": "calendar_year"})
        assert single.status_code == 200, single.text
        warnings = single.json()["warnings"]
        assert len(warnings) == 1
        assert year_level["name"] in warnings[0] and "Business date" in warnings[0]
        assert "Unrelated" not in warnings[0]
        async with factory() as db:
            dim = await db.get(Dimension, year_id)
            assert dim.id == year_id and dim.name == "calendar_year"
            assert (await db.get(Persona, persona_id)).default_filters == {
                str(year_id): 2025, str(region_id): ["EMEA", "APAC"], "@year": 2024,
            }
            agg = await db.get(AggregateDefinition, aggregate_id)
            assert agg.grain == ["calendar_year", "region"]
            assert agg.grain_physical_cols == [year_name, "region"]
            assert agg.status == "pending"

        # Bulk rename also keeps both dimension IDs and the parameter override.
        bulk = await client.post(f"{path}/bulk-rename-attributes", json={"renames": [
            {"type": "dimension", "id": str(year_id), "name": "fiscal_year"},
            {"type": "dimension", "id": str(region_id), "name": "sales_region"},
        ]})
        assert bulk.status_code == 200, bulk.text
        async with factory() as db:
            assert (await db.get(Dimension, year_id)).name == "fiscal_year"
            assert (await db.get(Dimension, region_id)).name == "sales_region"
            assert (await db.get(Persona, persona_id)).default_filters == {
                str(year_id): 2025, str(region_id): ["EMEA", "APAC"], "@year": 2024,
            }
            agg = await db.get(AggregateDefinition, aggregate_id)
            assert agg.grain == ["fiscal_year", "sales_region"]
            assert agg.grain_physical_cols == [year_name, "region"]
            assert agg.status == "pending"

        # Destructive deletion paths remain refused while a persona default filter depends on the dimension.
        table_path = f"{path}/sources/{source}/tables/{table}"
        hierarchy_path = f'{path}/hierarchies/{hierarchy["id"]}'
        headers = {"X-Impact-Acknowledged": "true"}
        for url in (
            f"{path}/dimensions/{year_id}",
            f'{hierarchy_path}/levels/{year_level["id"]}',
            hierarchy_path,
            table_path,
        ):
            result = await client.delete(url, headers=headers)
            assert result.status_code == 409, result.text
            assert "Year reader" in result.json()["detail"], result.text

        classification_path = f"{table_path}/apply-classification"
        body = {"changes": [
            _change(year_level["key_attribute"]["id"], "none", source="user_defined_attribute"),
        ]}
        refused = await client.post(classification_path, json=body, headers=headers)
        analysis_id = _classification_analysis_for_persona(refused, year_id, persona_id, "Year reader")
        confirmed = await client.post(
            classification_path, json=body, headers={"X-Impact-Acknowledged": analysis_id},
        )
        assert confirmed.status_code == 409, confirmed.text
        assert "Year reader" in confirmed.json()["detail"], confirmed.text
        async with factory() as db:
            assert (await db.get(Dimension, year_id)).name == "fiscal_year"
            assert (await db.get(Persona, persona_id)).default_filters == {
                str(year_id): 2025, str(region_id): ["EMEA", "APAC"], "@year": 2024,
            }
            assert await db.get(HierarchyLevel, uuid.UUID(year_level["id"])) is not None
            assert await db.get(HierarchyDefinition, uuid.UUID(hierarchy["id"])) is not None
            assert await db.get(ModelTable, table) is not None


@pytest.mark.asyncio
async def test_dimension_and_measure_editors_share_the_model_namespace(client, monkeypatch, tenant_schema_pool):
    """Bug-14538: create, single update and bulk rename agree in both directions."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, _source, table, columns, measure_id, *_ = await _seed(db)
            await acquire_model_definition_lock(db, model)
            dim = Dimension(model_id=model, name="Region", source_column_id=columns[1])
            other = Dimension(model_id=model, name="Location", source_column_id=columns[1])
            db.add_all([dim, other])
            await db.commit()
            dim_id, other_id = dim.id, other.id
        _patch_sessions(monkeypatch, factory)
        path = f"/api/v1/projects/{project}/models/{model}"
        backing = {"source_table_id": str(table), "source_column_name": "other"}
        for name in ("AMOUNT", "region", "Region"):
            created = await client.post(f"{path}/dimensions", json={**backing, "name": name})
            assert created.status_code == 409, created.text
            renamed = await client.patch(f"{path}/dimensions/{other_id}", json={"name": name})
            assert renamed.status_code == 409, renamed.text
        batch = await client.post(f"{path}/bulk-rename-attributes", json={
            "renames": [{"type": "dimension", "id": str(other_id), "name": "AMOUNT"}],
        })
        assert batch.status_code == 409, batch.text
        reverse = await client.post(f"{path}/measures", json={
            **backing, "name": "REGION", "default_agg": "sum",
        })
        assert reverse.status_code == 409, reverse.text
        reverse = await client.patch(f"{path}/measures/{measure_id}", json={"name": "REGION"})
        assert reverse.status_code == 409, reverse.text
        case_only = await client.patch(f"{path}/dimensions/{dim_id}", json={"name": "region"})
        assert case_only.status_code == 200, case_only.text
        assert case_only.json()["name"] == "region"


@pytest.mark.asyncio
async def test_the_api_refuses_a_table_name_with_a_dot_in_one_part(client, monkeypatch, tenant_schema_pool):
    """Bug-18778: the panel refused such a name, the API stored it. PostgreSQL
    names have two parts, so a third one is a dot inside a schema or table."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, source, *_ = await _seed(db)
        _patch_sessions(monkeypatch, factory)
        path = f"/api/v1/projects/{project}/models/{model}/sources/{source}/tables"

        async def add(name):
            return await client.post(path, json={
                "table_type": "fact", "physical_name": name, "display_name": "Orders",
            })

        for name in ("a.b.c", '"a.b".orders', "a.b.c.d", "sales..orders"):
            refused = await add(name)
            assert refused.status_code == 422, refused.text
            assert "a schema or table whose own name contains a dot cannot be added" in refused.json()["detail"]
        accepted = await add("sales.orders")
        assert accepted.status_code == 201, accepted.text
        async with factory() as db:
            stored = (await db.scalars(select(ModelTable.physical_name).where(ModelTable.model_id == model))).all()
        assert set(stored) == {"classification_source", "sales.orders"}


@pytest.mark.asyncio
async def test_bulk_dimension_rename_updates_aggregate_grain(client, monkeypatch, tenant_schema_pool):
    """Bug-13701 / Bug-14713: a bulk rename moves aggregate grain, and refuses
    an item of unknown type instead of leaving it unrenamed."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, source, _table, columns, *_ = await _seed(db)
            source_row = await db.get(DataSource, source)
            target = DataTarget(model_id=model, project_connection_id=source_row.project_connection_id,
                                target_type="postgresql", display_name="Target", config={})
            region = Dimension(model_id=model, name="region", source_column_id=columns[1])
            year = Dimension(model_id=model, name="year", source_column_id=columns[2], is_time_dim=True)
            db.add_all([target, region, year])
            await db.flush()
            aggregate = AggregateDefinition(
                model_id=model, target_id=target.id, physical_table_name="summary",
                status="fresh", grain=["region", "year"], grain_physical_cols=["region", "year"],
            )
            db.add(aggregate)
            await db.commit()
            aggregate_id, region_id, year_id = aggregate.id, region.id, year.id
        _patch_sessions(monkeypatch, factory)
        path = f"/api/v1/projects/{project}/models/{model}"
        result = await client.post(f"{path}/bulk-rename-attributes", json={"renames": [
            {"type": "dimension", "id": str(region_id), "name": "sales_region"},
            {"type": "Dimension", "id": str(year_id), "name": "report_year"},
        ]})
        assert result.status_code == 422, result.text
        result = await client.post(f"{path}/bulk-rename-attributes", json={"renames": [
            {"type": "dimension", "id": str(region_id), "name": "sales_region"},
            {"type": "dimension", "id": str(year_id), "name": "report_year"},
        ]})
        assert result.status_code == 200, result.text
        result = await client.delete(f"{path}/dimensions/{region_id}", headers={"X-Impact-Acknowledged": "true"})
        assert result.status_code == 409, result.text
        assert "summary" in result.json()["detail"]
        async with factory() as db:
            aggregate = await db.get(AggregateDefinition, aggregate_id)
            assert aggregate.grain == ["sales_region", "report_year"]
            assert aggregate.grain_physical_cols == ["region", "year"]
            assert aggregate.status == "pending"
            assert (await db.get(Dimension, region_id)).name == "sales_region"
            assert (await db.get(Dimension, year_id)).name == "report_year"


@pytest.mark.asyncio
async def test_published_dimension_rename_keeps_persona_filters_on_the_same_rows(
    client, override_auth, monkeypatch, tenant_schema_pool,
):
    """Preserve governed rows across renames, including reuse of a published name."""
    src = f"src_pub_rename_{uuid.uuid4().hex[:10]}"
    source_engine = create_async_engine(_DB_URL, future=True)
    compiler = None
    compiler_errors = None
    try:
        async with source_engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{src}"'))
            await conn.execute(text(
                f'CREATE TABLE "{src}".sales_rows ('
                'sale_year integer, region text, fiscal_year integer, amount numeric)'
            ))
            await conn.execute(text(
                f'INSERT INTO "{src}".sales_rows (sale_year, region, fiscal_year, amount) VALUES '
                "(2024, 'EMEA', 2024, 100), "
                "(2025, 'EMEA', 2024, 250), "
                "(2025, 'APAC', 2025, 50), "
                "(2025, 'EMEA', 2025, 75)"
            ))

        async with _isolated_schema(pool=tenant_schema_pool) as (factory, schema):
            async with factory() as db:
                project_id, connection_id = await _seed_project(db)
                db.add(UserAccessBinding(
                    project_id=project_id, user_identity=override_auth.email, role="modeler",
                ))
                model = Model(
                    project_id=project_id,
                    slug=f"pub-rename-{uuid.uuid4().hex[:8]}",
                    display_name="Published Rename",
                    seed=uuid.uuid4().hex,
                )
                db.add(model)
                await db.flush()
                await acquire_model_definition_lock(db, model.id)
                db.add(TenantSetting(key="query_log.retention_days", value_json=0))
                source = DataSource(
                    model_id=model.id, project_connection_id=connection_id,
                    source_type="postgresql", display_name="Source", config={},
                )
                target = DataTarget(
                    model_id=model.id, project_connection_id=connection_id,
                    target_type="postgresql", display_name="Target", config={},
                )
                db.add_all([source, target])
                await db.flush()
                table = ModelTable(
                    model_id=model.id, source_id=source.id,
                    physical_name=f"{src}.sales_rows", alias="sales_rows",
                    display_name="Sales", table_type="fact",
                )
                group = FactGroup(model_id=model.id, name="Sales", slug="sales")
                db.add_all([table, group])
                await db.flush()
                db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table.id))
                sale_year_col = ModelColumn(model_table_id=table.id, column_name="sale_year", data_type="integer")
                region_col = ModelColumn(model_table_id=table.id, column_name="region", data_type="text")
                fiscal_col = ModelColumn(model_table_id=table.id, column_name="fiscal_year", data_type="integer")
                amount_col = ModelColumn(model_table_id=table.id, column_name="amount", data_type="numeric")
                db.add_all([sale_year_col, region_col, fiscal_col, amount_col])
                await db.flush()
                year_dim = Dimension(
                    model_id=model.id, name="year", source_column_id=sale_year_col.id, is_time_dim=True,
                )
                region_dim = Dimension(model_id=model.id, name="region", source_column_id=region_col.id)
                fiscal_dim = Dimension(
                    model_id=model.id, name="fiscal_year", source_column_id=fiscal_col.id, is_time_dim=True,
                )
                spare_dim = Dimension(model_id=model.id, name="amount_band", source_column_id=amount_col.id)
                amount_measure = Measure(
                    model_id=model.id, name="amount", source_column_id=amount_col.id,
                    data_type="numeric", default_agg="sum",
                )
                param = ModelParameter(
                    model_id=model.id, name="@year", param_type="number", default_value=2024,
                )
                aggregate = AggregateDefinition(
                    model_id=model.id, target_id=target.id,
                    physical_table_name="sales_year_summary", status="fresh",
                    grain=["year", "region"], grain_physical_cols=["year", "region"],
                )
                db.add(ModelParameter(model_id=model.id, name="@codes", param_type="multi_value"))
                db.add_all([year_dim, region_dim, fiscal_dim, spare_dim, amount_measure, param, aggregate])
                await db.flush()
                persona = Persona(
                    model_id=model.id, name="Year reader", slug="year_reader",
                    audience_roles=["viewer"],
                    default_filters={str(year_dim.id): 2025, str(region_dim.id): "EMEA", "@year": 2024},
                )
                fiscal_persona = Persona(
                    model_id=model.id, name="Fiscal reader", slug="fiscal_reader",
                    audience_roles=["viewer"], default_filters={str(fiscal_dim.id): 2025},
                )
                db.add_all([persona, fiscal_persona])
                await db.flush()
                v1 = ModelVersion(
                    model_id=model.id, version_number=1, created_by="modeller",
                    snapshot_json=await snapshot_model(model.id, db),
                )
                db.add(v1)
                await db.flush()
                model.deployed_version_id = v1.id
                model.last_published_version_id = v1.id
                model.deploy_epoch = 1
                await db.commit()
                model_id, model_slug = model.id, model.slug
                year_id, fiscal_id, spare_id = year_dim.id, fiscal_dim.id, spare_dim.id
                region_id, source_id, table_id, fiscal_col_id = region_dim.id, source.id, table.id, fiscal_col.id
                persona_id, aggregate_id, v1_id = persona.id, aggregate.id, v1.id
                fiscal_persona_id = fiscal_persona.id

            override_auth.role = "tenant_admin"
            _patch_publication(monkeypatch, factory)

            router_dir = Path(__file__).resolve().parents[3] / "query-router"
            compiler_script = (
                "import asyncio, json, sys, traceback, uuid\n"
                "from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker\n"
                "from shared.db.models import Model\n"
                "from src.api.governed_query import _prepare_governed_stages\n"
                "from src.parsing.sql_parser import parse_sql_to_ir\n"
                "from src.rewrite.source_sql import rewrite_for_source\n"
                "from src.semantic.snapshot_resolver import invalidate, reset_request_pins\n"
                "async def main():\n"
                "    engine = create_async_engine(sys.argv[2], connect_args={'server_settings': {'search_path': sys.argv[1]}})\n"
                "    try:\n"
                "        while line := await asyncio.to_thread(sys.stdin.readline):\n"
                "            body = json.loads(line)\n"
                "            try:\n"
                "                invalidate(body['model_id'])\n"
                "                reset_request_pins()\n"
                "                async with async_sessionmaker(engine)() as db:\n"
                "                    model = await db.get(Model, uuid.UUID(body['model_id']))\n"
                "                    query = parse_sql_to_ir(body['sql'], str(model.id), protocol='jdbc')\n"
                "                    prepared = await _prepare_governed_stages(\n"
                "                        query, db, model_id=model.id, principal=None,\n"
                "                        persona=None, persona_id=body['persona_id'],\n"
                "                    )\n"
                "                    packet = {'sql': await rewrite_for_source(prepared.bound, db, target_dialect='postgres')}\n"
                "            except Exception:\n"
                "                packet = {'error': traceback.format_exc()}\n"
                "            print(json.dumps(packet), flush=True)\n"
                "    finally:\n"
                "        await engine.dispose()\n"
                "asyncio.run(main())\n"
            )
            compiler_errors = tempfile.TemporaryFile()
            compiler = await asyncio.create_subprocess_exec(
                sys.executable, "-c", compiler_script, schema, _DB_URL,
                cwd=router_dir,
                env={**os.environ, "PYTHONPATH": os.pathsep.join((str(router_dir), str(router_dir.parents[1])))},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=compiler_errors,
            )

            async def _run_governed(dim_name: str):
                sql = f'SELECT "{dim_name}", "region", SUM("amount") FROM "{model_slug}" GROUP BY "{dim_name}", "region"'
                compiler.stdin.write((json.dumps({
                    "model_id": str(model_id), "persona_id": str(persona_id), "sql": sql,
                }) + "\n").encode())
                await compiler.stdin.drain()
                reply = await asyncio.wait_for(compiler.stdout.readline(), 45)
                if not reply:
                    compiler_errors.seek(0)
                    raise AssertionError(compiler_errors.read().decode())
                packet = json.loads(reply)
                assert "error" not in packet, packet.get("error")
                async with source_engine.connect() as conn:
                    rows = (await conn.execute(text(packet["sql"]))).all()
                return [(int(r[0]), str(r[1]), Decimal(r[2])) for r in rows]

            base = f"/api/v1/projects/{project_id}/models/{model_id}"
            expected_rows = [(2025, "EMEA", Decimal("325"))]
            ack = {"X-Impact-Acknowledged": "true"}

            async def _persona_filter_dimensions():
                async with factory() as db:
                    db.info["tenant_id"] = "test-tenant"
                    graph = await ModelDependencyLoader(db).load(project_id, model_id)
                assert [row for row in graph.unresolved_definitions if row[0] == "persona"] == []
                return {row.id: set(row.default_filter_dimension_ids) for row in graph.personas}

            expected_filter_dimensions = {
                str(persona_id): {str(year_id), str(region_id)},
                str(fiscal_persona_id): {str(fiscal_id)},
            }

            # 1. Governed query before draft rename uses published dimension "year".
            assert await _run_governed("year") == expected_rows

            # 2. Draft rename keeps live persona defaults aligned with deployed v1 until deployment.
            renamed = await client.patch(f"{base}/dimensions/{year_id}", json={"name": "calendar_year"})
            assert renamed.status_code == 200, renamed.text
            async with factory() as db:
                assert (await db.get(Dimension, year_id)).name == "calendar_year"
                assert (await db.get(Persona, persona_id)).default_filters == {
                    str(year_id): 2025, str(region_id): "EMEA", "@year": 2024,
                }
                agg = await db.get(AggregateDefinition, aggregate_id)
                assert agg.grain == ["calendar_year", "region"]
                assert agg.grain_physical_cols == ["year", "region"]
                assert agg.status == "pending"
                assert (await db.get(Model, model_id)).deployed_version_id == v1_id
            assert await _run_governed("year") == expected_rows

            # 2b. The pending single and bulk renames keep each live filter bound to its
            # dimension by identity, so deletion and reclassification stay refused.
            bulk_pending = await client.post(f"{base}/bulk-rename-attributes", json={"renames": [
                {"type": "dimension", "id": str(fiscal_id), "name": "fiscal_period"},
            ]})
            assert bulk_pending.status_code == 200, bulk_pending.text
            assert await _persona_filter_dimensions() == expected_filter_dimensions
            for dimension_id, persona_name in (
                (year_id, "Year reader"),
                (fiscal_id, "Fiscal reader"),
            ):
                result = await client.delete(f"{base}/dimensions/{dimension_id}", headers=ack)
                assert result.status_code == 409, result.text
                assert persona_name in result.json()["detail"], result.text

            classification_path = f"{base}/sources/{source_id}/tables/{table_id}/apply-classification"
            body = {"changes": [_change(fiscal_col_id, "none")]}
            refused = await client.post(classification_path, json=body, headers=ack)
            analysis_id = _classification_analysis_for_persona(refused, fiscal_id, fiscal_persona_id, "Fiscal reader")
            confirmed = await client.post(
                classification_path, json=body, headers={"X-Impact-Acknowledged": analysis_id},
            )
            assert confirmed.status_code == 409, confirmed.text
            assert "Fiscal reader" in confirmed.json()["detail"], confirmed.text
            async with factory() as db:
                assert (await db.get(Dimension, year_id)).name == "calendar_year"
                assert (await db.get(Dimension, fiscal_id)).name == "fiscal_period"
                assert (await db.get(Model, model_id)).deployed_version_id == v1_id
                assert (await db.get(Persona, persona_id)).default_filters == {
                    str(year_id): 2025, str(region_id): "EMEA", "@year": 2024,
                }
                assert (await db.get(Persona, fiscal_persona_id)).default_filters == {str(fiscal_id): 2025}
            # A dimension that only takes over the published name of the
            # filtered dimension is not protected by that filter.
            inherited = await client.post(f"{base}/bulk-rename-attributes", json={"renames": [
                {"type": "dimension", "id": str(spare_id), "name": "year"},
            ]})
            assert inherited.status_code == 200, inherited.text
            spare_deleted = await client.delete(f"{base}/dimensions/{spare_id}", headers=ack)
            assert spare_deleted.status_code == 204, spare_deleted.text
            assert await _run_governed("year") == expected_rows

            # 3. Persona edits made while the rename is pending still work against the published name.
            edited = await client.patch(
                f"{base}/personas/{persona_id}", json={"description": "Edited during pending rename"},
            )
            assert edited.status_code == 200, edited.text
            async def check_codes(response, members):
                expected = coerce_parameter_value("multi_value", members, "@codes")
                async with factory() as db:
                    saved = await db.get(Persona, late_persona_id)
                    reopened = await client.get(f"{base}/personas/{late_persona_id}")
                    assert reopened.status_code == 200, reopened.text
                    for filters in (
                        response.json()["default_filters"], saved.default_filters, reopened.json()["default_filters"],
                    ):
                        actual = filters["@codes"]
                        assert list(map(type, actual)) == list(map(type, members))
                        assert coerce_parameter_value("multi_value", actual, "@codes") == expected

            late_created = await client.post(f"{base}/personas", json={
                "name": "Late year reader", "slug": "late_year_reader",
                "audience_roles": ["viewer"], "default_filters": {str(year_id): 2025, "@codes": [1e16]},
            })
            assert late_created.status_code == 201, late_created.text
            late_persona_id = uuid.UUID(late_created.json()["id"])
            await check_codes(late_created, [1e16])
            for codes in ([10000000000000000], [1e16], ["007", 9007199254740993, -1e20, 1.25e+21, 1.0, 1]):
                changed = await client.patch(
                    f"{base}/personas/{late_persona_id}",
                    json={"default_filters": {str(year_id): 2025, "@codes": codes}},
                )
                assert changed.status_code == 200, changed.text
                await check_codes(changed, codes)

            # Changing only a number's integer or decimal form is saved.
            for member in (2025.0, 2025):
                respelled = await client.patch(
                    f"{base}/personas/{late_persona_id}",
                    json={"default_filters": {str(year_id): member}},
                )
                assert respelled.status_code == 200, respelled.text
                async with factory() as db:
                    stored = (await db.get(Persona, late_persona_id)).default_filters[str(year_id)]
                    assert type(stored) is type(member)

            saved_v2 = await client.post(f"{base}/versions")
            assert saved_v2.status_code == 200, saved_v2.text
            v2_id = uuid.UUID(saved_v2.json()["id"])

            # Old names cannot be authored, even while a rename is pending.
            invalid = await client.patch(
                f"{base}/personas/{late_persona_id}",
                json={"default_filters": {"year": 2025}},
            )
            assert invalid.status_code == 422, invalid.text
            assert invalid.json()["detail"]["error_code"] == "PERSONA_DEFAULT_FILTER_UNKNOWN_DIMENSION"

            deployed_v2 = await client.post(f"{base}/deploy", json={"version_id": str(v2_id)})
            assert deployed_v2.status_code == 200, deployed_v2.text
            async with factory() as db:
                current = await db.get(Model, model_id)
                assert (current.deployed_version_id, current.deploy_epoch) == (v2_id, 2)
                assert (await db.get(Persona, persona_id)).default_filters == {
                    str(year_id): 2025, str(region_id): "EMEA", "@year": 2024,
                }
                assert (await db.get(Persona, late_persona_id)).default_filters == {str(year_id): 2025}
                assert (await db.get(Persona, fiscal_persona_id)).default_filters == {str(fiscal_id): 2025}
            assert await _run_governed("calendar_year") == expected_rows
            assert await _persona_filter_dimensions() == {
                **expected_filter_dimensions, str(late_persona_id): {str(year_id)},
            }

            # Reusing the old name for another dimension leaves the filter on its original ID.
            ambiguous_bulk = await client.post(f"{base}/bulk-rename-attributes", json={"renames": [
                {"type": "dimension", "id": str(year_id), "name": "reporting_year"},
                {"type": "dimension", "id": str(fiscal_id), "name": "calendar_year"},
            ]})
            assert ambiguous_bulk.status_code == 200, ambiguous_bulk.text
            saved_v3 = await client.post(f"{base}/versions")
            assert saved_v3.status_code == 200, saved_v3.text
            v3_id = uuid.UUID(saved_v3.json()["id"])
            deployed_v3 = await client.post(f"{base}/deploy", json={"version_id": str(v3_id)})
            assert deployed_v3.status_code == 200, deployed_v3.text
            async with factory() as db:
                current = await db.get(Model, model_id)
                assert (current.deployed_version_id, current.deploy_epoch) == (v3_id, 3)
                assert (await db.get(Persona, persona_id)).default_filters == {
                    str(year_id): 2025, str(region_id): "EMEA", "@year": 2024,
                }
                assert (await db.get(Persona, late_persona_id)).default_filters == {str(year_id): 2025}
                assert (await db.get(Dimension, year_id)).name == "reporting_year"
                assert (await db.get(Dimension, fiscal_id)).name == "calendar_year"
                assert (await db.get(AggregateDefinition, aggregate_id)).grain == ["reporting_year", "region"]
            assert await _run_governed("reporting_year") == expected_rows

            # The prior version predates this live mapping rule's dimension path.
            async with factory() as db:
                await acquire_model_definition_lock(db, model_id)
                db.add(RowSecurityRule(
                    model_id=model_id, name="Reporting year mapping", dimension_path="sales.reporting_year",
                    rule_type="user_mapping", mapping_table_id=table_id,
                    mapping_user_column="region", mapping_value_column="sale_year",
                ))
                await db.commit()
            refused = await client.post(f"{base}/deploy", json={"version_id": str(v2_id)})
            assert refused.status_code == 409, refused.text
            assert "Reporting year mapping" in refused.json()["detail"]
            assert "sales.reporting_year" in refused.json()["detail"]
            async with factory() as db:
                current = await db.get(Model, model_id)
                assert (current.deployed_version_id, current.deploy_epoch) == (v3_id, 3)
    finally:
        if compiler is not None:
            if compiler.stdin is not None:
                compiler.stdin.close()
            try:
                await asyncio.wait_for(compiler.wait(), 5)
            except asyncio.TimeoutError:
                compiler.kill()
                await compiler.wait()
        if compiler_errors is not None:
            compiler_errors.close()
        async with source_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{src}" CASCADE'))
        await source_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["blocked", "creation_collision", "missing_attribute", "unacknowledged"])
async def test_failed_classification_preserves_original_fields(client, monkeypatch, tenant_schema_pool, failure):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, source, table, columns, measure_id, uda, uda_measure = await _seed(db)
            if failure == "blocked":
                db.add(KPI(model_id=model, name="Uses amount", expression='measure("amount")', kpi_type="simple_measure"))
            elif failure == "unacknowledged":
                source_row = await db.get(DataSource, source)
                target = DataTarget(model_id=model, project_connection_id=source_row.project_connection_id, target_type="postgresql", display_name="Metadata fixture target", config={})
                db.add(target)
                await db.flush()
                aggregate = AggregateDefinition(model_id=model, target_id=target.id, physical_table_name="classification_no_physical_table", status="fresh", grain=[])
                db.add(aggregate)
                await db.flush()
                db.add(AggregateColumn(aggregate_definition_id=aggregate.id, measure_id=measure_id, physical_col_name="amount_sum", stat_type="sum"))
            elif failure == "creation_collision":
                db.add(Dimension(model_id=model, name="occupied", source_column_id=columns[2]))
            await db.commit()
        _patch_sessions(monkeypatch, factory)
        changes = [_change(columns[0], "dimension", "amount_dimension")]
        if failure == "creation_collision":
            changes.append(_change(columns[1], "dimension", "occupied"))
        elif failure == "missing_attribute":
            changes.append(_change(uuid.uuid4(), "dimension", "missing"))
        result = await client.post(
            f"/api/v1/projects/{project}/models/{model}/sources/{source}/tables/{table}/apply-classification",
            json={"changes": changes},
            headers={"X-Impact-Acknowledged": "true"} if failure == "blocked" else {},
        )
        assert result.status_code in (404, 409), result.text
        if failure == "blocked":
            assert result.json()["detail"]["code"] == "MODEL_DEPENDENCY_CONFLICT"
        elif failure == "unacknowledged":
            assert result.json()["detail"]["code"] == "IMPACT_ACKNOWLEDGEMENT_REQUIRED"
        async with factory() as check:
            assert await check.get(Measure, measure_id) is not None
            assert await check.get(Measure, uda_measure) is not None
            assert (await check.execute(select(Dimension).where(Dimension.model_id == model, Dimension.name == "amount_dimension"))).scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_validation_warns_when_an_attribute_measure_aggregates_the_key_itself(
    client, monkeypatch, tenant_schema_pool,
):
    """Bug-17781 / Bug-14193: only the value of an attribute measure determines its warning."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, _, table_id, columns, _, uda_id, _ = await _seed(db)
            await acquire_model_definition_lock(db, model)
            key = await db.get(ModelColumn, columns[1])
            key.is_primary_key = True
            attribute = await db.get(UserDefinedAttribute, uda_id)
            attribute.expression = f"CASE WHEN {key.column_name} > 0 THEN amount ELSE 0 END"
            projected_key = UserDefinedAttribute(
                model_id=model, table_id=table_id, name="projected_key",
                expression=f'("{key.column_name}")', output_data_type="numeric", validated=True,
            )
            db.add(projected_key)
            await db.flush()
            key_measure = Measure(
                model_id=model, name="key_total", user_defined_attribute_id=projected_key.id,
                data_type="numeric", default_agg="sum",
            )
            db.add_all([
                key_measure,
                UserDefinedAttributeColumnRef(attribute_id=uda_id, column_id=key.id),
                UserDefinedAttributeColumnRef(attribute_id=uda_id, column_id=columns[0]),
                UserDefinedAttributeColumnRef(attribute_id=projected_key.id, column_id=key.id),
            ])
            await db.commit()
            key_measure_id = key_measure.id
        _patch_sessions(monkeypatch, factory)
        monkeypatch.setattr(validation, "get_tenant_db", tables.get_tenant_db)

        path = f"/api/v1/projects/{project}/models/{model}/validate"
        response = await client.post(path)

        assert response.status_code == 200, response.text
        (warning,) = response.json()["measure_warnings"]
        assert warning["column_id"] == str(columns[1])
        assert warning["suggested_role"] == "dimension"
        assert "declared key" in warning["reason"]
        async with factory.begin() as db:
            await acquire_model_definition_lock(db, model)
            await db.delete(await db.get(Measure, key_measure_id))
        condition_only = await client.post(path)
        assert condition_only.status_code == 200, condition_only.text
        assert condition_only.json()["measure_warnings"] == []


@pytest.mark.asyncio
async def test_explicit_classification_saves_physical_uda_and_date_changes_together(client, monkeypatch, tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, source, table, columns, measure_id, uda, uda_measure = await _seed(db)
            hidden_column = await db.get(ModelColumn, columns[0])
            hidden_column.is_hidden = True
            hidden_column.hidden_reason = "user"
            await db.commit()
        _patch_sessions(monkeypatch, factory)
        path = f"/api/v1/projects/{project}/models/{model}/sources/{source}/tables/{table}/apply-classification"
        result = await client.post(path, json={"changes": [
            _change(columns[0], "dimension", "amount_dimension"),
            _change(uda, "dimension", "calculated_dimension", "user_defined_attribute"),
            _change(columns[2], "date_key", "report_date"),
        ]})
        assert result.status_code == 200, result.text
        assert result.json()["dimensions_created"] == 3
        async with factory() as check:
            assert await check.get(Measure, measure_id) is None
            assert await check.get(Measure, uda_measure) is None
            hidden = await check.get(ModelColumn, columns[0])
            assert (hidden.is_hidden, hidden.hidden_reason) == (True, "user")
            assert (await check.get(ModelColumn, columns[2])).is_hidden is False
            rows = list((await check.execute(select(Dimension).where(Dimension.model_id == model))).scalars())
            by_name = {row.name: row for row in rows}
            assert by_name["amount_dimension"].source_column_id == columns[0]
            assert by_name["calculated_dimension"].user_defined_attribute_id == uda
            assert by_name["report_date"].is_time_dim is True
            date_dimension_id = by_name["report_date"].id
        result = await client.post(path, json={"changes": [_change(columns[2], "dimension", "unused_name")]})
        assert result.status_code == 200, result.text
        async with factory() as check:
            date = await check.get(Dimension, date_dimension_id)
            assert date.name == "report_date"
            assert date.is_time_dim is False
        response = await client.patch(f"/api/v1/projects/{project}/models/{model}/dimensions/{date_dimension_id}", json={"display_name": "Report date"})
        assert response.status_code == 200, response.text
        assert response.json()["display_name"] == "Report date"
        async with factory() as check:
            assert (await check.get(Dimension, date_dimension_id)).display_name == "Report date"
        # Hiding an unclassified column and explicitly unclassifying it again
        # is the existing unhide operation; unrelated transitions retain flags.
        result = await client.post(path, json={"changes": [_change(columns[1], "ignore")]})
        assert result.status_code == 200, result.text
        async with factory() as check:
            column = await check.get(ModelColumn, columns[1])
            assert (column.is_hidden, column.hidden_reason) == (True, "user")
        result = await client.post(path, json={"changes": [_change(columns[1], "none")]})
        assert result.status_code == 200, result.text
        async with factory() as check:
            column = await check.get(ModelColumn, columns[1])
            assert (column.is_hidden, column.hidden_reason) == (False, None)


@pytest.mark.asyncio
async def test_automatic_classification_names_shared_columns_uniquely(client, monkeypatch, tenant_schema_pool):
    """Columns named like another table's fields get fields of their own.

    Guards Bug-14184: the automatic form wrote fields directly, named after
    the bare column, and a name already used by another table's field ended
    in a server error.
    """
    long_name = "a" * 255
    taken_prefixed_name = "customers_" + "a" * 245
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, source, table, columns, _measure, _uda, _uda_measure = await _seed(db)
            db.add_all([
                Dimension(model_id=model, name=name, source_column_id=columns[1])
                for name in ("other", long_name, taken_prefixed_name)
            ])
            customers = ModelTable(
                model_id=model, source_id=source, physical_name="public.customers",
                alias="customers", display_name="Customers", table_type="dim_detail",
            )
            db.add(customers)
            await db.flush()
            shared = [ModelColumn(model_table_id=customers.id, column_name=name, data_type="text")
                      for name in ("other", "region", long_name)]
            db.add_all(shared)
            await db.commit()
            customers_id, shared_ids = customers.id, [column.id for column in shared]
        _patch_sessions(monkeypatch, factory)
        path = f"/api/v1/projects/{project}/models/{model}/sources/{source}/tables/{customers_id}/apply-classification"
        result = await client.post(path, json={"overrides": [
            {"column_id": str(column_id), "role": "dimension"} for column_id in shared_ids
        ]})
        assert result.status_code == 200, result.text
        assert result.json()["dimensions_created"] == 3
        async with factory() as check:
            rows = (await check.execute(
                select(Dimension.source_column_id, Dimension.name).where(Dimension.model_id == model)
            )).all()
            assert {column: name for column, name in rows if column in shared_ids} == {
                shared_ids[0]: "customers_other",
                shared_ids[1]: "region",
                shared_ids[2]: "customers_2_" + "a" * 243,
            }
        # A second run finds the fields by their columns and adds none.
        result = await client.post(path, json={"overrides": [
            {"column_id": str(column_id), "role": "dimension"} for column_id in shared_ids
        ]})
        assert result.status_code == 200, result.text
        assert result.json()["dimensions_created"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [False, True])
async def test_published_statistic_survives_acknowledged_draft_removal(
    client, override_auth, monkeypatch, direct,
):
    from datetime import datetime, timezone
    from shared.model_snapshot.preflight import validate_snapshot_values
    from shared.model_snapshot.import_contracts import SnapshotSchemaError
    from shared.semantic.model_validator import deployed_model_structure, validate_aggregate
    from src.api import aggregates

    override_auth.role = "tenant_admin"
    # The source and materialisation tables are DDL, so do not borrow the pooled schema.
    async with _isolated_schema() as (factory, schema):
        async with factory() as db:
            project, model, source, table, columns, measure_id, uda, uda_measure = await _seed(db)
            await acquire_model_definition_lock(db, model)
            db.add(TenantSetting(key="query_log.retention_days", value_json=0))
            db.add(UserDefinedAttributeColumnRef(attribute_id=uda, column_id=columns[0]))
            group = FactGroup(model_id=model, name="Sales", slug="sales")
            db.add(group)
            await db.flush()
            db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table))
            await db.execute(text('CREATE TABLE classification_source (amount numeric, other numeric, business_date date)'))
            await db.execute(text('INSERT INTO classification_source (amount) VALUES (10), (20)'))
            await db.execute(text('CREATE TABLE classification_summary AS SELECT SUM(amount) AS amount__sum FROM classification_source'))
            source_row = await db.get(DataSource, source)
            target = DataTarget(model_id=model, project_connection_id=source_row.project_connection_id, target_type="postgresql", display_name="Metadata fixture target", config={})
            db.add(target)
            await db.flush()
            current = await db.get(Model, model)
            current.target_id = target.id
            await db.flush()
            version = ModelVersion(model_id=model, version_number=1, created_by="modeller",
                                   snapshot_json=await snapshot_model(model, db))
            db.add(version)
            await db.flush()
            current.deployed_version_id = current.last_published_version_id = version.id
            current.deploy_epoch = 1
            aggregate = AggregateDefinition(
                model_id=model, target_id=target.id, physical_table_name="classification_summary",
                target_schema=schema, status="fresh", grain=[], creation_reason="manual",
                last_refreshed_at=datetime.now(timezone.utc), built_for_version_id=version.id, built_for_epoch=1,
            )
            persona = Persona(model_id=model, name="Classification reader", slug="classification_reader", included_measure_ids=[str(uda_measure)], included_dimension_ids=[])
            db.add_all([aggregate, persona])
            await db.flush()
            db.add(AggregateColumn(aggregate_definition_id=aggregate.id, measure_id=measure_id, physical_col_name="amount__sum", stat_type="sum"))
            await db.commit()
            persona_id, aggregate_id = persona.id, aggregate.id
        _patch_publication(monkeypatch, factory)
        monkeypatch.setattr(aggregates, "get_tenant_db", tables.get_tenant_db)
        base = f"/api/v1/projects/{project}/models/{model}"

        async def assert_published_statistic():
            async with factory() as check:
                current = await check.get(Model, model)
                assert (current.deployed_version_id, current.deploy_epoch) == (version.id, 1)
                summary = await check.get(AggregateDefinition, aggregate_id)
                assert (summary.status, summary.invalid_reason, summary.is_stale) == ("fresh", None, False)
                deployed = await deployed_model_structure(model, check)
                assert deployed is not None
                assert await validate_aggregate(summary, check, structure=deployed) is None
                assert await check.scalar(text("SELECT amount__sum FROM classification_summary")) == 30
                statistic = (await check.scalars(select(AggregateColumn).where(
                    AggregateColumn.aggregate_definition_id == aggregate_id,
                ))).one()
                assert (statistic.measure_id, statistic.stat_type) == (measure_id, "sum")
            response = await client.get(f"{base}/aggregates/{aggregate_id}")
            assert response.status_code == 200, response.text
            assert response.json()["measure_names"] == ["amount"]

        await assert_published_statistic()
        path = f"/api/v1/projects/{project}/models/{model}/sources/{source}/tables/{table}/apply-classification"
        body = {"changes": [
            _change(columns[0], "dimension", "amount_dimension"),
            _change(uda, "dimension", "calculated_dimension", "user_defined_attribute"),
        ]}
        result = await client.post(path, json=body)
        assert result.status_code == 409, result.text
        detail = result.json()["detail"]
        assert detail["code"] == "IMPACT_ACKNOWLEDGEMENT_REQUIRED"
        reports = [detail["impact"], *detail.get("additional_impacts", [])]
        assert {report["target"]["object_id"] for report in reports} == {str(measure_id), str(uda_measure)}
        assert any(report["summary"]["by_object_type"].get("aggregate") for report in reports)
        assert any(report["summary"]["by_object_type"].get("persona") for report in reports)
        # Cancel means no retry: both originals and their dependents are intact.
        async with factory() as check:
            assert await check.get(Measure, measure_id) is not None
            assert await check.get(Measure, uda_measure) is not None
            assert (await check.get(Persona, persona_id)).included_measure_ids == [str(uda_measure)]
            assert (await check.execute(select(Dimension).where(Dimension.model_id == model))).scalars().all() == []
        only_first = {"X-Impact-Acknowledged": reports[0]["analysis_id"]}
        result = await client.post(path, json=body, headers=only_first)
        assert result.status_code == 409, result.text

        async with factory() as db:
            db.add(Persona(
                model_id=model, name="Another reader", slug="another_reader",
                included_measure_ids=[str(uda_measure)], included_dimension_ids=[],
            ))
            await db.commit()
        original = {"X-Impact-Acknowledged": ",".join(report["analysis_id"] for report in reports)}
        result = await client.post(path, json=body, headers=original)
        assert result.status_code == 409, result.text
        fresh = result.json()["detail"]
        fresh_reports = [fresh["impact"], *fresh["additional_impacts"]]
        assert sum(report["summary"]["by_object_type"].get("persona", 0) for report in fresh_reports) == 2
        async with factory() as check:
            assert await check.get(Measure, measure_id) is not None
            assert await check.get(Measure, uda_measure) is not None
        if direct:
            preview = await client.delete(f"{base}/measures/{measure_id}")
            assert preview.status_code == 409, preview.text
            preview_detail = preview.json()["detail"]
            assert preview_detail["code"] == "IMPACT_ACKNOWLEDGEMENT_REQUIRED", preview_detail
            deleted = await client.delete(
                f"{base}/measures/{measure_id}",
                headers={"X-Impact-Acknowledged": preview_detail["impact"]["analysis_id"]},
            )
            assert deleted.status_code == 204, deleted.text
            await assert_published_statistic()
            body["changes"] = body["changes"][1:]
            result = await client.post(path, json=body)
            assert result.status_code == 409, result.text
            detail = result.json()["detail"]
            reports = [detail["impact"], *detail.get("additional_impacts", [])]
        acknowledged = {
            "X-Impact-Acknowledged": ",".join(
                report["analysis_id"] for report in (reports if direct else fresh_reports)
            ),
        }
        result = await client.post(path, json=body, headers=acknowledged)
        assert result.status_code == 200, result.text
        async with factory() as check:
            assert await check.get(Measure, measure_id) is None
            assert await check.get(Measure, uda_measure) is None
            assert (await check.get(Persona, persona_id)).included_measure_ids == []
        await assert_published_statistic()

        result = await client.post(path, json={"changes": [_change(columns[0], "measure", "amount")]})
        assert result.status_code == 200, result.text
        assert result.json()["measures_created"] == 1
        async with factory() as check:
            replacement = (await check.scalars(select(Measure).where(
                Measure.model_id == model, Measure.name == "amount",
            ))).one()
            assert replacement.id != measure_id
            bundle = await snapshot_model(model, check, include_aggregates=True)
            exported = bundle["aggregates"][0]["columns"][0]
            assert exported["measure_id"] is None
            exported["measure_id"] = str(measure_id)
            with pytest.raises(SnapshotSchemaError, match="measure_id.*absent from this snapshot"):
                validate_snapshot_values(bundle)
        await assert_published_statistic()

        saved = await client.post(f"{base}/versions")
        assert saved.status_code == 200, saved.text
        published = await client.post(f"{base}/deploy", json={"version_id": saved.json()["id"]})
        assert published.status_code == 200, published.text
        async with factory() as check:
            current = await check.get(Model, model)
            assert (str(current.deployed_version_id), current.deploy_epoch) == (saved.json()["id"], 2)
            summary = await check.get(AggregateDefinition, aggregate_id)
            assert summary.status == "disabled" and summary.invalid_reason


@pytest.mark.asyncio
async def test_measure_catalogue_batches_backing_reads_and_keeps_values(client, monkeypatch, tenant_schema_pool, capsys):
    """Bug-7185: list metadata reads stay bounded as physical/UDA/composite fields grow."""
    from sqlalchemy import event
    from shared.db.models import FactGroup, FactGroupTableBinding, ProjectCrossModelRecipe

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model, _source, table, _columns, first_measure, _uda, _second_measure = await _seed(db)
            await acquire_model_definition_lock(db, model)
            group = FactGroup(model_id=model, name='Catalogue', slug='catalogue')
            db.add(group)
            await db.flush()
            db.add(FactGroupTableBinding(fact_group_id=group.id, model_table_id=table))
            await db.commit()
            group_id = group.id
        _patch_sessions(monkeypatch, factory)
        counts = []
        deployed_counts = []
        expected = {}
        engine = factory.kw['bind'].sync_engine
        for count in (1, 12):
            async with factory() as db:
                await acquire_model_definition_lock(db, model)
                for index in range(len(expected) // 3, len(expected) // 3 + count):
                    column = ModelColumn(model_table_id=table, column_name=f'catalogue_c_{index:02}', data_type='numeric', is_hidden=bool(index % 2))
                    attribute = UserDefinedAttribute(model_id=model, table_id=table, name=f'catalogue_u_{index:02}', expression='amount * 3', output_data_type='numeric', validated=True)
                    db.add_all([column, attribute])
                    await db.flush()
                    left, right = str(uuid.uuid4()), str(uuid.uuid4())
                    program = {'kind':'composite_measure','operands':[
                        {'id':operand,'name':operand,'model_id':str(model),'fact_group_id':str(group_id),'measure_ids':[str(measure)],'dimension_bindings':[]}
                        for operand,measure in ((left,first_measure),(right,first_measure))],
                        'combine':{'op':'add','args':[{'ref':{'operand_id':operand,'measure_id':str(measure)}} for operand,measure in ((left,first_measure),(right,first_measure))]},
                        'output':{'shape':'measure','alignment':[],'columns':[{'name':'total','data_type':'numeric','source':None}]}}
                    recipe = ProjectCrossModelRecipe(project_id=project, name=f'catalogue_p_{index:02}', parameters=[], steps=[], semantic_program=program)
                    db.add(recipe)
                    await db.flush()
                    rows = [Measure(model_id=model,name=f'catalogue_m_{index:02}',source_column_id=column.id,data_type='numeric',default_agg='sum'),
                        Measure(model_id=model,name=f'catalogue_a_{index:02}',user_defined_attribute_id=attribute.id,data_type='numeric',default_agg='sum'),
                        Measure(model_id=model,name=f'catalogue_p_{index:02}',measure_type='composite',semantic_program_id=recipe.id,data_type='numeric',default_agg='sum')]
                    db.add_all(rows)
                    expected[rows[0].name] = (column.column_name,None,bool(index % 2),None)
                    expected[rows[1].name] = (None,attribute.name,False,None)
                    expected[rows[2].name] = (None,None,False,program['combine'])
                await db.commit()
            selects = []
            def observe(_conn,_cursor,statement,_parameters,_context,_many):
                if statement.lstrip().upper().startswith('SELECT'):
                    selects.append(statement)
            event.listen(engine,'before_cursor_execute',observe)
            try:
                response = await client.get(f'/api/v1/projects/{project}/models/{model}/measures')
            finally:
                event.remove(engine,'before_cursor_execute',observe)
            assert response.status_code == 200,response.text
            rows = response.json()
            assert [row['name'] for row in rows] == sorted(row['name'] for row in rows)
            for row in rows:
                if row['name'] in expected:
                    column,attribute,hidden,combine = expected[row['name']]
                    assert (row['source_column_name'],row['user_defined_attribute_name'],row['is_hidden']) == (column,attribute,hidden)
                    assert (row['composite_program']['combine'] if row['composite_program'] else None) == combine
                    if column or attribute:
                        assert row['source_table_id'] == str(table)
            counts.append(len(selects))
            # Use the real stored snapshot boundary; the catalogue's deployed
            # branch must not hydrate backing rows from the mutable draft.
            from shared.db.models import ModelVersion
            from shared.model_snapshot.serialiser import snapshot_model
            async with factory() as db:
                await acquire_model_definition_lock(db, model)
                version = ModelVersion(model_id=model, version_number=len(counts),
                    snapshot_json=await snapshot_model(model, db), summary='Catalogue fixture', created_by='test')
                db.add(version)
                await db.flush()
                (await db.get(Model,model)).deployed_version_id = version.id
                await db.commit()
            monkeypatch.setattr("src.api._field_surface.bound_field_surface", AsyncMock(return_value={
                "model_id": str(model), "deployed_version_id": str(version.id),
                "persona_id": str(uuid.uuid4()), "fact_group_id": None,
                "measures": [row["id"] for row in rows],
                "dimensions": [], "hierarchies": [], "columns": [], "user_defined_attributes": [], "targets": [],
            }))
            selects.clear()
            event.listen(engine,'before_cursor_execute',observe)
            try:
                deployed = await client.get(f'/api/v1/projects/{project}/models/{model}/measures',
                    params={'deployed_only':'true','include_hidden':'true'})
            finally:
                event.remove(engine,'before_cursor_execute',observe)
            assert deployed.status_code == 200,deployed.text
            assert [row['name'] for row in deployed.json()] == [row['name'] for row in rows]
            deployed_counts.append(len(selects))
        with capsys.disabled():
            print(f'G18 measure catalogue small/large SELECT counts: draft={counts}, deployed={deployed_counts}; final measures={len(rows)}')
        assert counts[1] <= counts[0] + 2,counts
        assert deployed_counts[1] <= deployed_counts[0] + 2,deployed_counts


@pytest.mark.asyncio
async def test_measure_catalogue_omits_foreign_backing_metadata(client, monkeypatch, tenant_schema_pool):
    """Bug-7185/8989: batched read predicates omit foreign ids like missing ones."""
    from shared.db.models import ProjectCrossModelRecipe
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project,model,*_ = await _seed(db)
            foreign_project,foreign_model,_source,foreign_table,foreign_columns,*_rest = await _seed(db)
            foreign_uda = UserDefinedAttribute(model_id=foreign_model,table_id=foreign_table,name='FOREIGN_SECRET_UDA',expression='amount * 9',output_data_type='numeric',validated=True)
            recipe = ProjectCrossModelRecipe(project_id=foreign_project,name='FOREIGN_SECRET_PROGRAM',parameters=[],steps=[],semantic_program={'operands':[{'id':'FOREIGN_SECRET_OPERAND'}],'combine':{'ref':'FOREIGN_SECRET'}})
            db.add_all([foreign_uda,recipe])
            await db.flush()
            db.add_all([Measure(model_id=model,name='foreign_column',source_column_id=foreign_columns[0],data_type='numeric',default_agg='sum'),
                Measure(model_id=model,name='foreign_uda',user_defined_attribute_id=foreign_uda.id,data_type='numeric',default_agg='sum'),
                Measure(model_id=model,name='foreign_program',semantic_program_id=recipe.id,measure_type='composite',data_type='numeric',default_agg='sum')])
            await db.commit()
        _patch_sessions(monkeypatch,factory)
        response = await client.get(f'/api/v1/projects/{project}/models/{model}/measures')
        assert response.status_code==200,response.text
        selected={row['name']:row for row in response.json() if row['name'].startswith('foreign_')}
        assert len(selected)==3
        assert all(row['source_column_name'] is None and row['user_defined_attribute_name'] is None and row['source_table_id'] is None and row['composite_program'] is None for row in selected.values())
        assert 'FOREIGN_SECRET' not in response.text
