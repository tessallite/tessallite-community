"""Bug-8380 project exports keep every model on the project read session."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from shared.model_snapshot.project_serialiser import ProjectExportError, export_project

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_project_models_use_the_same_session_as_project_sections():
    project_id = uuid4()
    model_id = uuid4()
    project = SimpleNamespace(slug="project", display_name="Project", is_active=True)
    model = SimpleNamespace(id=model_id)
    models_result = MagicMock()
    models_result.scalars.return_value.all.return_value = [model]
    db = AsyncMock()
    db.get = AsyncMock(return_value=project)
    db.execute = AsyncMock(return_value=models_result)
    snapshot_model_mock = AsyncMock(
        return_value={"model": {"id": str(model_id)}}
    )

    with patch(
        "shared.model_snapshot.project_serialiser.snapshot_model",
        snapshot_model_mock,
    ):
        bundle = await export_project(
            project_id,
            db,
            tenant_slug="tenant",
            sections=set(),
        )

    assert bundle["models"] == [{"model": {"id": str(model_id)}}]
    snapshot_model_mock.assert_awaited_once_with(
        # A project export carries each model's aggregates.
        model_id, db, include_versions=True, include_aggregates=True
    )


@pytest.mark.asyncio
async def test_selected_export_keeps_history_only_recipe_without_live_section():
    """A deleted recipe remains in version history without a live project row."""
    project_id = uuid4()
    model_id = uuid4()
    project = SimpleNamespace(slug="project", display_name="Project", is_active=True)
    models_result = MagicMock()
    models_result.scalars.return_value.all.return_value = [
        SimpleNamespace(id=model_id)
    ]
    db = AsyncMock()
    db.get = AsyncMock(return_value=project)
    db.execute = AsyncMock(return_value=models_result)
    snapshot_model_mock = AsyncMock(
        return_value={
            "model": {"id": str(model_id)},
            "semantic_programs": [],
            "model_versions": [{
                "snapshot_json": {
                    "semantic_programs": [{"id": str(uuid4())}],
                }
            }],
        }
    )

    with patch(
        "shared.model_snapshot.project_serialiser.snapshot_model",
        snapshot_model_mock,
    ):
        bundle = await export_project(
            project_id,
            db,
            tenant_slug="tenant",
            sections=set(),
        )

    assert bundle["included_sections"] == []
    assert bundle["models"] == [snapshot_model_mock.return_value]
    assert bundle["models"][0]["model_versions"][0]["snapshot_json"]["semantic_programs"]


@pytest.mark.asyncio
async def test_selected_export_still_rejects_missing_current_recipe_section():
    project_id = uuid4()
    model_id = uuid4()
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(
        slug="project", display_name="Project", is_active=True,
    ))
    models_result = MagicMock()
    models_result.scalars.return_value.all.return_value = [SimpleNamespace(id=model_id)]
    db.execute = AsyncMock(return_value=models_result)
    with patch(
        "shared.model_snapshot.project_serialiser.snapshot_model",
        AsyncMock(return_value={
            "model": {"id": str(model_id)},
            "semantic_programs": [{"id": str(uuid4())}],
            "model_versions": [],
        }),
    ):
        with pytest.raises(ProjectExportError, match="cross_model_recipes"):
            await export_project(project_id, db, tenant_slug="tenant", sections=set())


@pytest.mark.asyncio
async def test_export_with_required_sections_keeps_current_and_history_pins():
    """F007: a complete selected declaration export remains producible."""
    project_id = uuid4()
    model_id = uuid4()
    project = SimpleNamespace(slug="project", display_name="Project", is_active=True)
    models_result = MagicMock()
    models_result.scalars.return_value.all.return_value = [
        SimpleNamespace(id=model_id)
    ]
    recipe_result = MagicMock()
    recipe_result.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.get = AsyncMock(return_value=project)
    db.execute = AsyncMock(side_effect=[recipe_result, models_result])
    snapshot = {
        "model": {"id": str(model_id)},
        "semantic_programs": [{"id": str(uuid4())}],
        "model_versions": [],
    }

    with patch(
        "shared.model_snapshot.project_serialiser.snapshot_model",
        AsyncMock(return_value=snapshot),
    ):
        bundle = await export_project(
            project_id,
            db,
            tenant_slug="tenant",
            sections={"cross_model_recipes"},
        )

    assert bundle["included_sections"] == ["cross_model_recipes"]
    assert bundle["models"] == [snapshot]
