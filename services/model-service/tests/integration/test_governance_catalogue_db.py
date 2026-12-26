"""Catalogue preview and sync over a committed model snapshot."""
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from sqlalchemy import func, select

from shared.db.models import (
    CollibraConnection, CollibraObjectMapping, CollibraSyncRun, ProjectSetting,
    SolidatusConnection, SolidatusObjectMapping, SolidatusSyncRun, UserAccessBinding,
)
from src.api import collibra, solidatus

from .test_glossary_publication_db import glossary_model  # noqa: F401 - shared fixture
from .test_versioning_consistency_db import _DB_URL

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no disposable versioning DB URL configured"),
]


@pytest.mark.parametrize(("vendor", "api", "connection_type", "run_type", "totals"), [
    ("collibra", collibra, CollibraConnection, CollibraSyncRun,
     ("assets_total", "relations_total", "attributes_total", "responsibilities_total")),
    ("solidatus", solidatus, SolidatusConnection, SolidatusSyncRun, ("nodes_total", "edges_total")),
])
async def test_catalogue_preview_and_run_history(
    client, glossary_model, monkeypatch, vendor, api, connection_type, run_type, totals,
):
    """Bug-14752: Preview matches sync, and only a sync recovers stranded run diagnostics."""
    factory, model, _, binding, _, _ = glossary_model
    async with factory() as db:
        actor = await db.get(UserAccessBinding, binding.id)
        actor.role = "modeler"
        db.add(ProjectSetting(project_id=model.project_id, key="metadata.authority.description",
                              value_json=vendor))
        connection = connection_type(
            project_id=model.project_id, model_id=model.id,
            display_name="Test catalogue", base_url="https://catalogue.example.invalid",
            encrypted_credentials=b"", is_active=True,
        )
        db.add(connection)
        await db.flush()
        connection_id = connection.id
        stranded = run_type(
            connection_id=connection_id, project_id=model.project_id, model_id=model.id,
            mode="dry_run", status="running",
            started_at=datetime.now(timezone.utc) - timedelta(hours=3),
        )
        db.add(stranded)
        await db.flush()
        stranded_id = stranded.id
        await db.commit()

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    monkeypatch.setattr(api, "get_tenant_db", tenant_db)
    prefix = f"/api/v1/projects/{model.project_id}/models/{model.id}/{vendor}"
    payload = {"connection_id": str(connection_id)}
    runs = await client.get(f"{prefix}/runs")
    assert runs.status_code == 200, runs.text
    assert [(r["id"], r["status"]) for r in runs.json()] == [(str(stranded_id), "running")]
    async with factory() as db:
        assert (await db.get(run_type, stranded_id)).finished_at is None

    preview = await client.post(f"{prefix}/export-preview", json=payload)
    assert preview.status_code == 200, preview.text
    sync = await client.post(f"{prefix}/sync", json={**payload, "dry_run": True})
    assert sync.status_code == 200, sync.text
    report = sync.json()
    assert report["status"] == "succeeded", report
    assert {key: preview.json()[key] for key in totals} == {key: report[key] for key in totals}
    assert report[totals[0]] > 0 and report[totals[1]] > 0
    async with factory() as db:
        current = await db.get(run_type, UUID(report["run_id"]))
        recovered = await db.get(run_type, stranded_id)
        assert current.status == "succeeded"
        assert recovered.status == "failed"
        assert recovered.finished_at is not None


@pytest.mark.parametrize(("vendor", "api", "connection_type", "mapping_type", "place"), [
    ("collibra", collibra, CollibraConnection, CollibraObjectMapping, "domain_id"),
    ("solidatus", solidatus, SolidatusConnection, SolidatusObjectMapping, "workspace_id"),
])
async def test_a_new_destination_starts_without_the_history_of_the_old_one(
    client, glossary_model, monkeypatch, vendor, api, connection_type, mapping_type, place,
):
    """Bug-15893: what one destination holds never decides what the next one is sent."""
    factory, model, _, binding, _, _ = glossary_model
    async with factory() as db:
        (await db.get(UserAccessBinding, binding.id)).role = "admin"
        edited, other = (connection_type(
            project_id=model.project_id, model_id=model.id, display_name=name,
            base_url="https://catalogue.example.invalid", encrypted_credentials=b"", is_active=True,
        ) for name in ("Edited", "Other"))
        db.add_all([edited, other])
        await db.flush()
        ids = edited.id, other.id
        await db.commit()

    async def tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    async def sent_objects():
        async with factory() as db:
            return [await db.scalar(select(func.count()).select_from(mapping_type).where(
                mapping_type.connection_id == i)) for i in ids]

    monkeypatch.setattr(api, "get_tenant_db", tenant_db)
    path = f"/api/v1/projects/{model.project_id}/models/{model.id}/{vendor}/config/{ids[0]}"
    for change, kept in (
        ({"display_name": "Renamed", "base_url": "https://catalogue.example.invalid"}, 1),
        ({"base_url": "https://second.example.invalid"}, 0),
        ({place: "another place"}, 0),
    ):
        async with factory() as db:
            for i, count in zip(ids, await sent_objects()):
                if not count:
                    db.add(mapping_type(
                        connection_id=i, tessallite_object_type="measure", tessallite_object_id="1",
                        tessallite_stable_key="measure:1", last_payload_hash="unchanged",
                    ))
            await db.commit()
        response = await client.put(path, json=change)
        assert response.status_code == 200, response.text
        assert await sent_objects() == [kept, 1], change
