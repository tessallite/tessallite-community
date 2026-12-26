"""Parameter name and dependency checks against stored model definitions."""
from __future__ import annotations

import uuid

import pytest

from shared.db.models import KPI, Model, ModelParameter, ModelVersion, NamedQuery, NamedSet, Persona, SavedQuery
from shared.model_snapshot.serialiser import snapshot_model
from src.api import parameters, tables
from src.api._model_lock import acquire_model_definition_lock
from tests.integration.test_table_classification_db import _patch_sessions, _seed
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]


async def test_rename_and_delete_protect_model_references(client, monkeypatch, tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            project, model_id, *_ = await _seed(db)
            another_model = Model(project_id=project, slug="other-model", display_name="Other", seed="other")
            db.add(another_model)
            await db.flush()
            parameter = ModelParameter(model_id=model_id, name="@Region", param_type="string", default_value="US")
            taken = ModelParameter(model_id=model_id, name="@Taken", param_type="number", default_value=1)
            named_list = NamedSet(
                model_id=model_id, name="Regions", expression="{}",
                list_type="sql_query", builder_definition={
                    "type": "sql_query", "query": "SELECT region FROM sales WHERE region = @REGION",
                },
            )
            calculated_list = NamedSet(
                model_id=model_id, name="RecordedRegions", expression="{}",
                list_type="sql_fixed", builder_definition={
                    "type": "topN", "saved_query": "SELECT region FROM sales WHERE region = @REGION",
                },
            )
            persona = Persona(model_id=model_id, name="Regional readers", slug="regional", default_filters={"@region": "US"})
            kpi = KPI(model_id=model_id, name="Revenue by region", business_definition={
                "filters": [{"mode": "parameter", "parameter_name": "@region"}],
            })
            private = SavedQuery(
                model_id=model_id, name="Private sales analysis", created_by="someone@example.test",
                query_text='SELECT region FROM sales WHERE region = @"Region"',
            )
            db.add_all([
                parameter, taken, named_list, calculated_list, persona, kpi, private,
                NamedQuery(model_id=model_id, name="@PrefixedQuery", definition_sql="SELECT amount FROM sales"),
                NamedQuery(model_id=model_id, name="ExistingQuery", definition_sql="SELECT amount FROM sales"),
                SavedQuery(
                    model_id=another_model.id, name="Another model's analysis", created_by="someone@example.test",
                    query_text="SELECT region FROM sales WHERE region = @Region",
                ),
                SavedQuery(
                    model_id=model_id, name="Literal text", created_by="user@example.com",
                    query_text="SELECT '@Region' FROM sales -- @Region",
                ),
            ])
            await db.commit()
            parameter_id = parameter.id
            referenced_ids = [(type(item), item.id) for item in (persona, kpi, private)]

        _patch_sessions(monkeypatch, factory)
        monkeypatch.setattr(parameters, "get_tenant_db", tables.get_tenant_db)
        monkeypatch.setattr(parameters, "acquire_model_definition_lock", acquire_model_definition_lock)
        base = f"/api/v1/projects/{project}/models/{model_id}/parameters"
        path = f"{base}/{parameter_id}"
        duplicate = await client.post(base, json={"name": "@REGION", "param_type": "string"})
        assert duplicate.status_code == 409, duplicate.text
        for name in ("@TAKEN", "@REGIONS", "@ExistingQuery", "@prefixedquery"):
            conflict = await client.put(path, json={"name": name})
            assert conflict.status_code == 409, conflict.text
            assert "already exists" in conflict.json()["detail"]

        rename = await client.put(path, json={"name": "@Territory"})
        delete = await client.delete(path)
        for refused in (rename, delete):
            assert refused.status_code == 409, refused.text
            detail = refused.json()["detail"]
            assert all(label in detail for label in (
                "Regions", "RecordedRegions", "Regional readers", "Revenue by region",
                "a saved query owned by another user",
            ))
            assert "Private sales analysis" not in detail
            assert "Another model's analysis" not in detail

        async with factory.begin() as db:
            assert (await db.get(ModelParameter, parameter_id)).name == "@Region"
            for entity, row_id in referenced_ids:
                await db.delete(await db.get(entity, row_id))
            # Leave a longer parameter name and literal text in the definitions.
            for item in (named_list, calculated_list):
                row = await db.get(NamedSet, item.id)
                row.builder_definition = {
                    "type": "sql_query", "query": "SELECT region FROM sales WHERE region = @RegionCode",
                }

        renamed = await client.put(path, json={"name": "@Territory"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["id"] == str(parameter_id)
        assert renamed.json()["name"] == "@Territory"
        assert renamed.json()["default_value"] == "US"

        removed = await client.delete(path)
        assert removed.status_code == 204, removed.text
        async with factory() as db:
            assert await db.get(ModelParameter, parameter_id) is None


async def _publish_parameters(factory, model_id, version_number):
    async with factory.begin() as db:
        await acquire_model_definition_lock(db, model_id)
        model = await db.get(Model, model_id)
        version = ModelVersion(
            model_id=model_id, version_number=version_number, created_by="user@example.com",
            snapshot_json=await snapshot_model(model_id, db),
        )
        db.add(version)
        await db.flush()
        model.deployed_version_id = version.id
        model.deploy_epoch += 1
        return version


async def test_admission_tracks_publication_while_the_editor_tracks_the_draft(
    client, monkeypatch, tenant_schema_pool,
):
    """Bug-17779 / Bug-14378: a draft rename takes effect for consumers on publication."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            project, model_id, *_ = await _seed(db)
        _patch_sessions(monkeypatch, factory)
        monkeypatch.setattr(parameters, "get_tenant_db", tables.get_tenant_db)
        monkeypatch.setattr(parameters, "acquire_model_definition_lock", acquire_model_definition_lock)
        base = f"/api/v1/projects/{project}/models/{model_id}/parameters"

        created = await client.post(base, json={
            "name": "@Region", "param_type": "string", "default_value": "US",
        })
        assert created.status_code == 201, created.text
        first = await _publish_parameters(factory, model_id, 1)
        renamed = await client.put(f"{base}/{created.json()['id']}", json={
            "name": "@Territory", "default_value": "GB",
        })
        assert renamed.status_code == 200, renamed.text

        draft = await client.get(base)
        assert [(row["name"], row["default_value"]) for row in draft.json()] == [("@Territory", "GB")]

        async def check(version_id, admitted, refused, name, default):
            expected = {"expected_deployed_version_id": str(version_id)}
            response = await client.get(base, params={**expected, "supplied_names": admitted})
            assert response.status_code == 200, response.text
            assert [(row["name"], row["default_value"]) for row in response.json()] == [(name, default)]
            rejected = await client.get(base, params={**expected, "supplied_names": refused})
            assert rejected.status_code == 422, rejected.text
            assert rejected.json()["detail"]["error_type"] == "undeclared_model_parameter"

        await check(first.id, "rEgIoN", "Territory", "@Region", "US")
        unpinned = await client.get(base, params={"supplied_names": "Region"})
        assert unpinned.status_code == 200, unpinned.text
        second = await _publish_parameters(factory, model_id, 2)
        await check(second.id, "Territory", "Region", "@Territory", "GB")
        stale = await client.get(base, params={
            "supplied_names": "Region", "expected_deployed_version_id": str(first.id),
        })
        assert stale.status_code == 409, stale.text


async def test_published_number_survives_edit_and_delete_restoration(client, monkeypatch, tenant_schema_pool):
    """Bug-17780: restore exact numeric values from the same JSON payloads history replays."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _):
        async with factory() as db:
            project, model_id, *_ = await _seed(db)
        _patch_sessions(monkeypatch, factory)
        monkeypatch.setattr(parameters, "get_tenant_db", tables.get_tenant_db)
        monkeypatch.setattr(parameters, "acquire_model_definition_lock", acquire_model_definition_lock)
        base = f"/api/v1/projects/{project}/models/{model_id}/parameters"
        exact = 9007199254740993
        created = await client.post(base, json={
            "name": "@Threshold", "param_type": "number",
            "default_value": str(exact), "allowed_values": [exact, exact + 1],
        })
        assert created.status_code == 201, created.text
        original_id = created.json()["id"]
        path = f"{base}/{original_id}"
        listed = await client.get(base)
        assert listed.status_code == 200, listed.text
        original, = listed.json()
        prior = {field: original[field] for field in ("default_value", "allowed_values")}
        assert prior == {"default_value": str(exact), "allowed_values": [str(exact), str(exact + 1)]}

        edited = await client.put(path, json={"default_value": str(exact + 1)})
        assert edited.status_code == 200, edited.text
        assert edited.json()["default_value"] == str(exact + 1)
        undone = await client.put(path, json={"default_value": prior["default_value"]})
        assert undone.status_code == 200, undone.text
        async with factory() as db:
            assert (await db.get(ModelParameter, uuid.UUID(original_id))).default_value == exact

        removed = await client.delete(path)
        assert removed.status_code == 204, removed.text
        restored = await client.post(base, json={
            **prior, "name": original["name"], "param_type": original["param_type"],
        })
        assert restored.status_code == 201, restored.text
        async with factory() as db:
            row = await db.get(ModelParameter, uuid.UUID(restored.json()["id"]))
            assert row.default_value == exact
            assert row.allowed_values == prior["allowed_values"]

        version = await _publish_parameters(factory, model_id, 1)
        async with factory() as db:
            published = await db.get(ModelVersion, version.id)
            parameter, = published.snapshot_json["model_parameters"]
        assert parameter["default_value"] == exact
        assert parameter["allowed_values"] == prior["allowed_values"]
