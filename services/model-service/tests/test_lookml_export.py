"""API tests for generated LookML project downloads."""
from __future__ import annotations

import io
import json
import types
import uuid
import zipfile
from unittest.mock import AsyncMock, patch

import pytest

from shared.db.models import ModelVersion

from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, async_gen_from, make_mock_db, make_model

pytestmark = pytest.mark.unit


_ORDER_ID = str(uuid.uuid4())


def _snapshot() -> dict:
    table_id = str(uuid.uuid4())
    return {
        "model": {"id": str(TEST_MODEL_ID), "slug": "test-model"},
        "tables": [
            {
                "id": table_id,
                "alias": "Orders",
                "display_name": "Orders",
                "table_type": "fact",
            }
        ],
        "columns": [
            {
                "id": _ORDER_ID,
                "model_table_id": table_id,
                "column_name": "order_id",
                "data_type": "integer",
                "is_primary_key": True,
            }
        ],
        "dimensions": [
            {
                "id": "dimension-order-id",
                "name": "Order ID",
                "display_name": "Order ID",
                "source_column_id": _ORDER_ID,
            }
        ],
        "measures": [],
        "joins": [],
        "fact_groups": [{"id": "group-orders", "model_id": str(TEST_MODEL_ID),
                         "table_bindings": [{"model_table_id": table_id}]}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("with_balance", [False, True], ids=["ordinary_measure", "with_balance"])
async def test_lookml_export_downloads_generated_archive_from_deployed_snapshot(client, with_balance) -> None:
    model = make_model()
    model.deployed_version_id = uuid.uuid4()
    db = make_mock_db()
    snapshot = _snapshot()
    snapshot["measures"] = [
        {"id": str(uuid.uuid4()), "name": "Order Count", "source_column_id": _ORDER_ID, "default_agg": "count"},
    ]
    expected_files = [
        "manifest.lkml",
        "models/test_model.model.lkml",
        "views/orders.view.lkml",
        "TESSALLITE_README.md",
    ]
    if with_balance:
        snapshot["measures"].append({
            "id": str(uuid.uuid4()),
            "name": "Closing Balance",
            "source_column_id": _ORDER_ID,
            "default_agg": "sum",
            "semi_additive_behavior": "last_non_empty",
        })
        expected_files.append("warnings.json")
    db.get = AsyncMock(
        return_value=types.SimpleNamespace(
            model_id=TEST_MODEL_ID,
            snapshot_json=snapshot,
        )
    )

    with (
        patch("src.api.lookml_export.get_tenant_db", async_gen_from(db)),
        patch("src.api.lookml_export._ensure_model_access", new=AsyncMock(return_value=model)),
    ):
        response = await client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/export/lookml",
            json={"connection": "tessallite_gateway"},
        )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["x-tessallite-lookml-warnings"] == ("1" if with_balance else "0")
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == expected_files
        model_lkml = archive.read("models/test_model.model.lkml").decode()
        # Bug-7311: the archive states the default-off gateway prerequisite.
        readme = archive.read("TESSALLITE_README.md").decode()
        view = archive.read("views/orders.view.lkml").decode()
        manifest = archive.read("manifest.lkml").decode()
        if with_balance:
            warning, = json.loads(archive.read("warnings.json"))
            assert "Closing Balance" in warning
            assert "measure: closing_balance {" not in view
    assert "LOOKER_GATEWAY_ENABLED=true" in readme
    assert "OFF by default" in readme
    assert 'connection: "tessallite_gateway"' in model_lkml
    assert "measure: order_count {" in view
    # The manifest names the deployed version the files were generated from.
    assert f'value: "{model.deployed_version_id}"' in manifest
    db.get.assert_awaited_once_with(ModelVersion, model.deployed_version_id)


@pytest.mark.asyncio
async def test_lookml_export_requires_deployed_model(client) -> None:
    model = make_model()
    model.deployed_version_id = None
    db = make_mock_db()

    with (
        patch("src.api.lookml_export.get_tenant_db", async_gen_from(db)),
        patch("src.api.lookml_export._ensure_model_access", new=AsyncMock(return_value=model)),
    ):
        response = await client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/export/lookml",
            json={"connection": "tessallite_gateway"},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "Deploy the model before exporting LookML."


@pytest.mark.asyncio
async def test_lookml_export_rejects_missing_deployed_version_snapshot(client) -> None:
    model = make_model()
    model.deployed_version_id = uuid.uuid4()
    db = make_mock_db()
    db.get = AsyncMock(return_value=None)

    with (
        patch("src.api.lookml_export.get_tenant_db", async_gen_from(db)),
        patch("src.api.lookml_export._ensure_model_access", new=AsyncMock(return_value=model)),
    ):
        response = await client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/export/lookml",
            json={"connection": "tessallite_gateway"},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "The deployed model version could not be found."


@pytest.mark.asyncio
async def test_bug10256_many_warnings_ship_in_the_archive_not_a_header(client) -> None:
    """Bug-10256 (round-4 R4-03): the warning list grows with the model, and a
    response header is bounded by the web proxy (nginx's default 4-8 KB), so a
    large export used to be undeliverable through the web app. Every warning
    text now travels in ``warnings.json`` inside the ZIP; headers stay small."""
    from src.api import lookml_export

    warnings = tuple(
        f"Skipped non-physical measure 'calculated_mesure_é_{i:03d}'; "
        "v1 does not translate calculated or variant SQL."
        for i in range(100)
    )
    model = make_model()
    model.deployed_version_id = uuid.uuid4()
    db = make_mock_db()
    db.get = AsyncMock(
        return_value=types.SimpleNamespace(model_id=TEST_MODEL_ID, snapshot_json=_snapshot())
    )
    emitted = types.SimpleNamespace(
        files={"manifest.lkml": 'project_name: "test_model"\n'},
        model_hash="a" * 64,
        warnings=warnings,
    )

    with (
        patch("src.api.lookml_export.get_tenant_db", async_gen_from(db)),
        patch("src.api.lookml_export._ensure_model_access", new=AsyncMock(return_value=model)),
        patch.object(lookml_export, "emit_project", return_value=emitted),
    ):
        response = await client.post(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/export/lookml",
            json={"connection": "tessallite_gateway"},
        )

    assert response.status_code == 200
    header_bytes = sum(len(k) + len(v) + 4 for k, v in response.headers.raw)
    assert header_bytes < 4096, f"response headers grew to {header_bytes} bytes"
    assert "x-tessallite-lookml-warning-details" not in response.headers
    assert response.headers["x-tessallite-lookml-warnings"] == "100"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert "manifest.lkml" in archive.namelist()
        assert json.loads(archive.read("warnings.json").decode("utf-8")) == list(warnings)
