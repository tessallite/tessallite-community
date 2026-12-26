"""Imported governance is validated and refused without authority or mutation.

Bug-6264's original silent downgrade was replaced by Group 2's explicit import
refusal contract. Valid admin definitions remain exact; non-admin privilege
escalation and malformed snapshots are rejected before any installation.
"""
from __future__ import annotations

import copy
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.api.import_export import EXPORT_FORMAT
from shared.model_snapshot.rehydrator import (
    ModelImportError, SnapshotSchemaError, _clamp_imported_certification,
)
from shared.model_snapshot.preflight import validate_snapshot_values
from src.auth.middleware import CurrentUser, get_current_user
from src.main import app

from .conftest import TEST_PROJECT_ID, TEST_TENANT, async_gen_from, make_mock_db

pytestmark = pytest.mark.unit


def _bundle():
    return {
        "kpis": [
            {"name": "A", "certification_status": "certified"},
            {"name": "B", "certification_status": "shared"},
            {"name": "C", "certification_status": "draft"},
            {"name": "D", "certification_status": "certified"},
        ],
        "named_sets": [
            {"name": "NS", "certification_status": "certified"},
        ],
    }


def test_non_admin_import_refuses_privileged_status_without_mutation():
    snap = _bundle()
    before = copy.deepcopy(snap)
    with pytest.raises(ModelImportError, match="administrator permission required") as refusal:
        _clamp_imported_certification(snap, is_admin=False)
    assert refusal.value.status_code == 403
    assert snap == before


def test_admin_import_preserves_status():
    snap = _bundle()
    _clamp_imported_certification(snap, is_admin=True)
    assert [k["certification_status"] for k in snap["kpis"]] == [
        "certified", "shared", "draft", "certified",
    ]
    assert snap["named_sets"][0]["certification_status"] == "certified"


@pytest.mark.asyncio
async def test_import_route_refuses_non_admin_privileged_governance():
    """A non-admin import cannot install or silently downgrade privileged rows.

    Administrator authority comes from the caller's project binding, not the
    token role: a token claiming ``admin`` without an admin binding is refused
    (Bug-14736).
    """
    modeler = CurrentUser(
        user_id="m@example.com", tenant_id=TEST_TENANT,
        email="m@example.com", role="admin",
    )
    caller_has_role = AsyncMock(return_value=False)
    app.dependency_overrides[get_current_user] = lambda: modeler
    try:
        rewritten = {
            "model": {},
            "kpis": [{"name": "K", "certification_status": "certified"}],
            "named_sets": [{"name": "NS", "certification_status": "shared"}],
        }
        captured = {}

        async def _capture_rehydrate(new_model_id, snapshot, tenant_db, **kw):
            captured["snapshot"] = snapshot

        db = make_mock_db()
        slug_result = MagicMock()
        slug_result.all.return_value = []
        db.execute = AsyncMock(return_value=slug_result)

        body = {
            "bundle": {
                "schema_version": 1,
                "export_format": EXPORT_FORMAT,
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "exported_from": {"model_id": str(uuid.uuid4())},
                "model_display_name": "Imported Model",
                "model_slug": "imported-model",
                "snapshot": {"model": {}},
            },
            "target_project_id": str(TEST_PROJECT_ID),
        }

        with (
            patch("src.api.import_export.get_tenant_db", async_gen_from(db)),
            patch("src.api.import_export._ensure_project_access", new=AsyncMock()),
            patch("src.api.import_export.caller_has_role", new=caller_has_role),
            patch(
                "shared.model_snapshot.importer.prepare_snapshot_for_import",
                new=MagicMock(return_value=(rewritten, [])),
            ),
            patch(
                "shared.model_snapshot.slug_utils.insert_model_with_slug_retry",
                new=AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4(), slug="imported-model"), "imported-model")),
            ),
            patch("shared.model_snapshot.rehydrator.rehydrate_into_live", new=_capture_rehydrate),
            patch("src.api.import_export.trigger_model_refresh", new=AsyncMock()),
        ):
            import httpx

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                resp = await client.post(
                    f"/api/v1/projects/{TEST_PROJECT_ID}/models/snapshot-import",
                    json=body,
                )

        assert resp.status_code == 403, resp.text
        assert "administrator permission required" in resp.json()["detail"]
        caller_has_role.assert_awaited_once_with(db, modeler, TEST_PROJECT_ID, "admin")
        assert captured == {}
        db.add.assert_not_called()
        db.commit.assert_not_awaited()
        assert rewritten["kpis"][0]["certification_status"] == "certified"
        assert rewritten["named_sets"][0]["certification_status"] == "shared"
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_bug_8134_two_fact_table_snapshot_import_rejects_clean_4xx_no_staging():
    """A two-fact snapshot-import bundle must have one owner group per fact.

    The incomplete bundle is rejected with a clean 4xx BEFORE any row is
    staged, because no FactGroup population boundary makes the model safe to
    publish.

    Bug-8134's registered remediation names the snapshot-import route
    (api/import_export.py:418-439, this endpoint) as its PRIMARY evidence
    path; the project-bundle import fix (project_rehydrator.py::
    _validate_bundle) covers only /projects/{p}/import (whole-project
    bundles), a DIFFERENT endpoint. This mirrors that fix's shape
    (is_fact_table over snapshot["tables"], BEFORE the destination Model row
    is staged) for THIS endpoint. ``insert_model_with_slug_retry`` and
    ``rehydrate_into_live`` are both patched with AsyncMocks so the proof is
    direct: with the fix, neither is ever called; pre-fix, both would be
    (the destination Model row staged, then rehydrate_into_live handed the
    two-fact snapshot) and the endpoint would 200.
    """
    modeler = CurrentUser(
        user_id="m@example.com", tenant_id=TEST_TENANT,
        email="m@example.com", role="modeler",
    )
    app.dependency_overrides[get_current_user] = lambda: modeler
    try:
        rewritten = {
            "model": {},
            "tables": [
                {"id": str(uuid.uuid4()), "physical_name": "orders", "table_type": "fact"},
                {"id": str(uuid.uuid4()), "physical_name": "shipments", "table_type": "fact"},
            ],
        }

        db = make_mock_db()
        slug_result = MagicMock()
        slug_result.all.return_value = []
        db.execute = AsyncMock(return_value=slug_result)

        body = {
            "bundle": {
                "schema_version": 1,
                "export_format": EXPORT_FORMAT,
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "exported_from": {"model_id": str(uuid.uuid4())},
                "model_display_name": "Two Fact",
                "model_slug": "two-fact",
                "snapshot": {"model": {}},
            },
            "target_project_id": str(TEST_PROJECT_ID),
        }

        mock_insert_model = AsyncMock(
            return_value=(SimpleNamespace(id=uuid.uuid4(), slug="two-fact"), "two-fact")
        )
        mock_rehydrate = AsyncMock()

        with (
            patch("src.api.import_export.get_tenant_db", async_gen_from(db)),
            patch("src.api.import_export._ensure_project_access", new=AsyncMock()),
            patch(
                "shared.model_snapshot.importer.prepare_snapshot_for_import",
                new=MagicMock(return_value=(rewritten, [])),
            ),
            patch(
                "shared.model_snapshot.slug_utils.insert_model_with_slug_retry",
                new=mock_insert_model,
            ),
            patch("shared.model_snapshot.rehydrator.rehydrate_into_live", new=mock_rehydrate),
            patch("src.api.import_export.trigger_model_refresh", new=AsyncMock()),
        ):
            import httpx

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                resp = await client.post(
                    f"/api/v1/projects/{TEST_PROJECT_ID}/models/snapshot-import",
                    json=body,
                )

        assert 400 <= resp.status_code < 500, resp.text
        assert "exactly one FactGroup owner" in resp.json()["detail"]
        mock_insert_model.assert_not_awaited()
        mock_rehydrate.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_complete_multi_fact_snapshot_import_reaches_rehydration():
    """A complete Sales/Budget population declaration is accepted by the
    model snapshot-import boundary and reaches the existing rehydrator; the
    import is audited before it commits (Bug-14211)."""
    modeler = CurrentUser(
        user_id="m@example.com", tenant_id=TEST_TENANT,
        email="m@example.com", role="modeler",
    )
    app.dependency_overrides[get_current_user] = lambda: modeler
    try:
        sales_id = str(uuid.uuid4())
        budget_id = str(uuid.uuid4())
        sales_group_id = str(uuid.uuid4())
        budget_group_id = str(uuid.uuid4())
        rewritten = {
            "model": {},
            "tables": [
                {"id": sales_id, "physical_name": "orders", "table_type": "fact"},
                {"id": budget_id, "physical_name": "budgets", "table_type": "fact"},
            ],
            "fact_groups": [
                {
                    "id": sales_group_id,
                    "table_bindings": [
                        {
                            "fact_group_id": sales_group_id,
                            "model_table_id": sales_id,
                        }
                    ],
                },
                {
                    "id": budget_group_id,
                    "table_bindings": [
                        {
                            "fact_group_id": budget_group_id,
                            "model_table_id": budget_id,
                        }
                    ],
                },
            ],
        }
        db = make_mock_db()
        slug_result = MagicMock()
        slug_result.all.return_value = []
        db.execute = AsyncMock(return_value=slug_result)
        body = {
            "bundle": {
                "schema_version": 1,
                "export_format": EXPORT_FORMAT,
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "exported_from": {"model_id": str(uuid.uuid4())},
                "model_display_name": "Two Fact",
                "model_slug": "two-fact",
                "snapshot": {"model": {}},
            },
            "target_project_id": str(TEST_PROJECT_ID),
        }
        mock_rehydrate = AsyncMock()
        new_model_id = uuid.uuid4()
        commits_before_audit: list[int] = []
        audit = AsyncMock(
            side_effect=lambda *a, **kw: commits_before_audit.append(db.commit.await_count)
        )
        with (
            patch("src.api.import_export.get_tenant_db", async_gen_from(db)),
            patch("src.api.import_export._ensure_project_access", new=AsyncMock()),
            patch(
                "shared.model_snapshot.importer.prepare_snapshot_for_import",
                new=MagicMock(return_value=(rewritten, [])),
            ),
            patch(
                "shared.model_snapshot.slug_utils.insert_model_with_slug_retry",
                new=AsyncMock(
                    return_value=(SimpleNamespace(id=new_model_id, slug="two-fact"), "two-fact")
                ),
            ),
            patch("shared.model_snapshot.rehydrator.rehydrate_into_live", new=mock_rehydrate),
            patch("src.api.import_export.audit_required", new=audit),
            patch("src.api.import_export.seed_technical_persona", new=AsyncMock()),
            patch("src.api.import_export.trigger_model_refresh", new=AsyncMock()),
        ):
            import httpx

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                resp = await client.post(
                    f"/api/v1/projects/{TEST_PROJECT_ID}/models/snapshot-import",
                    json=body,
                )

        assert resp.status_code == 200, resp.text
        mock_rehydrate.assert_awaited_once()
        assert mock_rehydrate.await_args.args[1]["fact_groups"] == rewritten["fact_groups"]
        audit.assert_awaited_once()
        assert audit.await_args.kwargs["action"] == "model.import"
        assert audit.await_args.kwargs["target_id"] == new_model_id
        assert commits_before_audit == [0]
        db.commit.assert_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_import_validates_shapes_and_preserves_omitted_governance():
    _clamp_imported_certification({}, is_admin=False)
    snap = {"kpis": [{"name": "no_status"}]}
    _clamp_imported_certification(snap, is_admin=False)
    assert "certification_status" not in snap["kpis"][0]
    for malformed in (None, "junk", {"certification_status": "pending"}):
        with pytest.raises(SnapshotSchemaError):
            validate_snapshot_values({"kpis": [malformed]})


def test_snapshot_preflight_refuses_overlapping_kpi_bands():
    overlapping = [
        {"label": "Critical", "color": "#ff0000", "min": None, "max": None},
        {"label": "Warning", "color": "#ffaa00", "min": None, "max": 1},
        {"label": "Good", "color": "#008000", "min": 1, "max": None},
    ]
    with pytest.raises(SnapshotSchemaError, match=r"kpis\[0\]\.presentation_meta\.bands: Band 1 overlaps band 0"):
        validate_snapshot_values({"kpis": [{"name": "q", "presentation_meta": {"bands": overlapping}}]})
    validate_snapshot_values({"kpis": [{"name": "q", "presentation_meta": {"bands": overlapping[1:]}}]})


@pytest.mark.asyncio
async def test_snapshot_import_refuses_a_cross_model_program_with_400():
    """A single-model bundle whose semantic program reads another model cannot
    be remapped on its own (only a project bundle remaps every operand model).
    The route refuses it with 400 and the reason, before any row is staged,
    instead of a bare 500 (Bug-10670)."""
    modeler = CurrentUser(
        user_id="m@example.com", tenant_id=TEST_TENANT,
        email="m@example.com", role="modeler",
    )
    app.dependency_overrides[get_current_user] = lambda: modeler
    try:
        own_model, other_model = str(uuid.uuid4()), str(uuid.uuid4())
        operand_id, measure_id = str(uuid.uuid4()), str(uuid.uuid4())
        program = {
            "kind": "composite_measure",
            "operands": [{
                "id": operand_id, "name": "sales", "model_id": other_model,
                "fact_group_id": str(uuid.uuid4()),
                "measure_ids": [measure_id], "dimension_bindings": [],
            }],
            "combine": {"ref": {"operand_id": operand_id, "measure_id": measure_id}},
            "output": {
                "shape": "scalar",
                "columns": [{
                    "name": "value", "data_type": "numeric",
                    "source": {"operand_id": operand_id, "measure_id": measure_id},
                }],
                "alignment": [],
            },
        }
        db = make_mock_db()
        slug_result = MagicMock()
        slug_result.all.return_value = []
        db.execute = AsyncMock(return_value=slug_result)
        insert = AsyncMock()
        body = {
            "bundle": {
                "schema_version": 1,
                "export_format": EXPORT_FORMAT,
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "exported_from": {"model_id": own_model},
                "model_display_name": "modell",
                "model_slug": "modell",
                "snapshot": {
                    "model": {"id": own_model},
                    "semantic_programs": [{
                        "id": str(uuid.uuid4()), "name": "Cross total",
                        "semantic_program": program,
                    }],
                },
            },
            "target_project_id": str(TEST_PROJECT_ID),
        }
        with (
            patch("src.api.import_export.get_tenant_db", async_gen_from(db)),
            patch("src.api.import_export._ensure_project_access", new=AsyncMock()),
            patch("shared.model_snapshot.slug_utils.insert_model_with_slug_retry", new=insert),
        ):
            import httpx

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                resp = await client.post(
                    f"/api/v1/projects/{TEST_PROJECT_ID}/models/snapshot-import",
                    json=body,
                )
        assert resp.status_code == 400, resp.text
        assert "project bundle" in resp.json()["detail"]
        insert.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_snapshot_rejects_unlisted_kpi_reductions_before_restore():
    with pytest.raises(SnapshotSchemaError) as error:
        validate_snapshot_values({
            "kpis": [{"name": "Closing balance", "inner_agg": "sum(1) + count", "outer_agg": ""}],
        })
    assert "kpis[0].inner_agg" in str(error.value)
    assert "kpis[0].outer_agg" in str(error.value)
    validate_snapshot_values({"kpis": [{"name": "Closing balance", "inner_agg": "sum", "outer_agg": "avg"}]})
