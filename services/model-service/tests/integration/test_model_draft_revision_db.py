"""A Model Builder write made from a stale view of the shared draft is refused.

Real Postgres, the real model-definition lock and the real model update handler,
reached over HTTP through the model service's draft-revision middleware. Two
tabs open the model at the same revision; the first tab's layout write is saved
and moves the revision; the second tab's write, made from the older view, is
refused with 409 and changes nothing until that tab reloads. A model update
made outside the Model Builder (no editor revision) is never refused, but still
moves the revision so open editors learn the model changed; other writes that
take the lock without an editor revision do not. A KPI save that changes
nothing reports no new revision, so the editor's next write is not refused.

Skipped unless ``TESSALLITE_VERSIONING_DB_URL`` points at a reachable Postgres.
"""
from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI

from shared.db.model_draft_revision import (
    MODEL_REVISION_CONFLICT_HEADER,
    MODEL_REVISION_HEADER,
    EditorRevisionMiddleware,
)
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import KPI, Model, Project
from shared.schemas.pydantic_models import KPIUpdate, ModelUpdate
from src.api.kpis import update_kpi
from src.api.models import update_model

from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no DB URL configured"),
]

_USER = types.SimpleNamespace(
    tenant_id="acme", raw_token="t", user_id="u@test", email="u@test",
    role="admin", is_embed=False,
)


@asynccontextmanager
async def _editor(tenant_schema_pool):
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project, model, kpi = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with factory() as db:
            db.add(Project(id=project, slug=f"p-{project.hex[:8]}", display_name="P"))
            db.add(Model(
                id=model, project_id=project, slug=f"m-{model.hex[:8]}",
                display_name="M", seed=uuid.uuid4().hex,
            ))
            await db.flush()
            db.add(KPI(id=kpi, model_id=model, name="revenue", display_name="Revenue"))
            await db.commit()

        app = FastAPI()
        app.add_middleware(EditorRevisionMiddleware)

        @app.patch("/api/v1/projects/{project_id}/models/{model_id}")
        async def patch_model(project_id: uuid.UUID, model_id: uuid.UUID, body: dict):
            # One session per request, rolled back and closed when the request
            # fails, so a refused write releases the model lock at once.
            async with factory() as session:
                async def _tenant_db(_tenant_id):
                    yield session

                with patch("src.api.models.get_tenant_db", new=_tenant_db):
                    updated = await update_model(
                        project_id, model_id, ModelUpdate(**body), current_user=_USER,
                    )
                return updated.model_dump(mode="json")

        @app.patch("/api/v1/projects/{project_id}/models/{model_id}/kpis/{kpi_id}")
        async def patch_kpi(project_id: uuid.UUID, model_id: uuid.UUID, kpi_id: uuid.UUID, body: dict):
            async with factory() as session:
                async def _tenant_db(_tenant_id):
                    yield session

                with patch("src.api.kpis.get_tenant_db", new=_tenant_db):
                    updated = await update_kpi(
                        project_id, model_id, kpi_id, KPIUpdate(**body), current_user=_USER,
                    )
                return updated.model_dump(mode="json")

        @app.post("/api/v1/projects/{project_id}/models/{model_id}/operational")
        async def operational_write(project_id: uuid.UUID, model_id: uuid.UUID):
            async with factory() as session:
                await acquire_model_definition_lock(session, model_id)
                await session.commit()

        async def stored() -> tuple[int, dict]:
            async with factory() as db:
                row = await db.get(Model, model)
                return row.dependency_revision, row.canvas_layout

        # The revision is checked by the real model lock, which tests/conftest.py
        # replaces with a no-op in this module for the mocked-session suites.
        with patch("src.api.models.audit", new=AsyncMock()), patch(
            "src.api.models.acquire_model_definition_lock", new=acquire_model_definition_lock,
        ), patch("src.api.kpis.audit_required", new=AsyncMock()), patch(
            "src.api.kpis.acquire_model_definition_lock", new=acquire_model_definition_lock,
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            ) as client:
                path = f"/api/v1/projects/{project}/models/{model}"
                yield client, path, stored, f"{path}/kpis/{kpi}"


async def test_a_write_from_a_stale_view_of_the_draft_is_refused(tenant_schema_pool):
    async with _editor(tenant_schema_pool) as (client, path, stored, _kpi_path):
        opened_at, _ = await stored()
        both_tabs = {MODEL_REVISION_HEADER: str(opened_at)}

        first = await client.patch(path, json={"canvas_layout": {"arranged": "tab one"}}, headers=both_tabs)
        assert first.status_code == 200, first.text
        assert first.headers[MODEL_REVISION_HEADER] == str(opened_at + 1)

        stale = await client.patch(path, json={"canvas_layout": {"arranged": "tab two"}}, headers=both_tabs)
        assert stale.status_code == 409
        assert stale.headers[MODEL_REVISION_CONFLICT_HEADER] == str(opened_at + 1)
        assert MODEL_REVISION_HEADER not in stale.headers
        assert await stored() == (opened_at + 1, {"arranged": "tab one"})

        # A write refused after the lock leaves the revision where it was.
        reloaded = {MODEL_REVISION_HEADER: str(opened_at + 1)}
        invalid = await client.patch(path, json={"target_id": str(uuid.uuid4())}, headers=reloaded)
        assert invalid.status_code in (404, 422)
        assert MODEL_REVISION_HEADER not in invalid.headers
        assert (await stored())[0] == opened_at + 1

        # After reloading, the second tab's write is saved.
        saved = await client.patch(path, json={"canvas_layout": {"arranged": "tab two"}}, headers=reloaded)
        assert saved.status_code == 200, saved.text
        assert saved.headers[MODEL_REVISION_HEADER] == str(opened_at + 2)
        assert await stored() == (opened_at + 2, {"arranged": "tab two"})

        # A write from outside the Model Builder (Explorer's rename) carries no
        # editor revision: it is saved without a check and moves the revision,
        # so the tab above is told the model changed elsewhere.
        renamed = await client.patch(path, json={"display_name": "Renamed in Explorer"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["display_name"] == "Renamed in Explorer"
        assert renamed.headers[MODEL_REVISION_HEADER] == str(opened_at + 3)
        assert (await stored())[0] == opened_at + 3
        before_rename = {MODEL_REVISION_HEADER: str(opened_at + 2)}
        behind = await client.patch(path, json={"canvas_layout": {"arranged": "tab two again"}}, headers=before_rename)
        assert behind.status_code == 409
        assert await stored() == (opened_at + 3, {"arranged": "tab two"})

        # Refused after the lock, it leaves the revision where it was.
        refused = await client.patch(path, json={"target_id": str(uuid.uuid4())})
        assert refused.status_code in (404, 422)
        assert (await stored())[0] == opened_at + 3

        # Operational writes take the same lock without an editor revision and
        # move nothing.
        operational = await client.post(f"{path}/operational")
        assert operational.status_code == 200, operational.text
        assert MODEL_REVISION_HEADER not in operational.headers
        assert (await stored())[0] == opened_at + 3


async def test_a_save_that_changes_nothing_leaves_the_editor_revision_current(tenant_schema_pool):
    """An editor resends the whole definition on every save. A save that
    changes nothing writes nothing, so it reports no new revision, and the
    editor's next write, made from the same view, is accepted."""
    async with _editor(tenant_schema_pool) as (client, _path, stored, kpi_path):
        opened_at, _ = await stored()
        seen = {MODEL_REVISION_HEADER: str(opened_at)}

        unchanged = await client.patch(kpi_path, json={"display_name": "Revenue"}, headers=seen)
        assert unchanged.status_code == 200, unchanged.text
        assert unchanged.json()["content_changed"] is False
        assert MODEL_REVISION_HEADER not in unchanged.headers
        assert (await stored())[0] == opened_at

        renamed = await client.patch(kpi_path, json={"display_name": "Net revenue"}, headers=seen)
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["content_changed"] is True
        assert renamed.json()["display_name"] == "Net revenue"
        assert renamed.headers[MODEL_REVISION_HEADER] == str(opened_at + 1)
        assert (await stored())[0] == opened_at + 1


async def test_a_layout_save_changes_only_the_entries_it_names(tenant_schema_pool):
    """The canvas saves only the layout entries it changed. Entries another
    write stored after the canvas loaded, such as a version revert, stay, and a
    save from a stale view is still refused (Bug-14676)."""
    async with _editor(tenant_schema_pool) as (client, path, stored, _kpi_path):
        opened_at, _ = await stored()

        # A revert in this tab restores a whole layout and moves the revision,
        # which the tab adopts; the canvas still shows its older layout.
        restored = {
            "notes": "restored notes",
            "theme": {"accent": "#123456"},
            "tables": {"a": {"x": 1, "y": 1}, "b": {"x": 2, "y": 2, "pinned": True}},
            "edges": {"j1": {"waypoints": [{"x": 5, "y": 6}]}, "j2": {"pathing": "straight"}},
        }
        revert = await client.patch(
            path, json={"canvas_layout": restored}, headers={MODEL_REVISION_HEADER: str(opened_at)},
        )
        assert revert.status_code == 200, revert.text

        # The user then moves table b and resets relationship j1.
        changes = {"tables": {"b": {"x": 20, "y": 2, "pinned": True}}, "edges": {"j1": None}}
        saved = await client.patch(
            path, json={"canvas_layout_changes": changes},
            headers={MODEL_REVISION_HEADER: str(opened_at + 1)},
        )
        assert saved.status_code == 200, saved.text
        merged = {
            "notes": "restored notes",
            "theme": {"accent": "#123456"},
            "tables": {"a": {"x": 1, "y": 1}, "b": {"x": 20, "y": 2, "pinned": True}},
            "edges": {"j2": {"pathing": "straight"}},
        }
        assert saved.json()["canvas_layout"] == merged
        assert await stored() == (opened_at + 2, merged)

        # A top-level key is replaced whole or removed.
        notes = await client.patch(
            path, json={"canvas_layout_changes": {"notes": None, "theme": {"accent": "#000000"}}},
            headers={MODEL_REVISION_HEADER: str(opened_at + 2)},
        )
        assert notes.status_code == 200, notes.text
        merged = {**merged, "theme": {"accent": "#000000"}}
        del merged["notes"]
        assert await stored() == (opened_at + 3, merged)

        # A save from a view older than the last change is refused.
        stale = await client.patch(
            path, json={"canvas_layout_changes": {"tables": {"a": None}}},
            headers={MODEL_REVISION_HEADER: str(opened_at + 1)},
        )
        assert stale.status_code == 409
        assert await stored() == (opened_at + 3, merged)

        # A malformed change set, or one sent with a whole layout, is refused
        # and changes nothing.
        current = {MODEL_REVISION_HEADER: str(opened_at + 3)}
        malformed = await client.patch(
            path, json={"canvas_layout_changes": {"tables": {"a": 5}}}, headers=current,
        )
        assert malformed.status_code == 422
        both = await client.patch(
            path, json={"canvas_layout": {}, "canvas_layout_changes": {"notes": "x"}}, headers=current,
        )
        assert both.status_code == 422
        assert await stored() == (opened_at + 3, merged)
