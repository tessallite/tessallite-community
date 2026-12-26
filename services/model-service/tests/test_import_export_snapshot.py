"""Contract tests for the single-model draft snapshot export."""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, make_mock_db, make_model

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_draft_snapshot_export_does_not_claim_the_deployed_version(client) -> None:
    """The bundle is the draft: it must not name the deployed version, or a
    reader such as the LookML command line would label the draft deployed.
    The export is audited before its read transaction commits."""
    model = make_model()
    model.deployed_version_id = uuid.uuid4()
    db = make_mock_db()
    mock_snapshot_model = AsyncMock(
        return_value={"data_sources": [], "data_targets": []}
    )

    @asynccontextmanager
    async def consistent_session(_tenant_id):
        yield db

    with (
        patch(
            "src.api.import_export.consistent_read_session",
            new=consistent_session,
        ),
        patch("src.api.import_export._ensure_model_access", new=AsyncMock(return_value=model)),
        patch("src.api.import_export.snapshot_model", new=mock_snapshot_model),
        patch("src.api.import_export.audit_required", new=AsyncMock()) as audit,
    ):
        response = await client.get(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/snapshot-export"
        )

    assert response.status_code == 200
    snapshot = response.json()["bundle"]["snapshot"]
    assert "exported_deployed_version_id" not in snapshot
    assert str(model.deployed_version_id) not in response.text
    # Only an export carries the model's aggregates.
    mock_snapshot_model.assert_awaited_once_with(
        TEST_MODEL_ID, db, include_aggregates=True
    )
    audit.assert_awaited_once()
    assert audit.await_args.args == (db,)
    assert audit.await_args.kwargs["action"] == "model.export"
    assert audit.await_args.kwargs["target_id"] == TEST_MODEL_ID
    assert audit.await_args.kwargs["detail"]["project_id"] == str(TEST_PROJECT_ID)
    db.commit.assert_awaited_once()
