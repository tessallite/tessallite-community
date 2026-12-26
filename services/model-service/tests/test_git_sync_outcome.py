"""Bug-10370: Git status is explicit while metadata remains authoritative."""
from __future__ import annotations

import logging
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from shared.db.models import Model
from shared.git.model_repo import GitConflictError, GitError, GitRemote
from src.api.versions import _record_git_outcome

from .conftest import NOW, TEST_MODEL_ID, TEST_PROJECT_ID, bound_model_session, client, make_mock_db, make_model
from .test_versions_rbac import _rbac_role

pytestmark = pytest.mark.unit
PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}"


def _version(status="failure", save_status=None):
    return types.SimpleNamespace(
        id=uuid.uuid4(), model_id=TEST_MODEL_ID, version_number=3,
        summary="saved", created_at=NOW, created_by="author@example.invalid",
        snapshot_json={"model": {"canvas_layout": {"x": 1}}},
        snapshot_unavailable=False, git_save_status=save_status or status,
        git_save_error="remote_unavailable", git_deploy_status=status,
        git_deploy_error="remote_unavailable",
    )


@pytest.mark.asyncio
async def test_save_returns_failure_outcome_without_rolling_back_version(client, caplog):
    caplog.set_level(logging.WARNING)
    model = make_model(slug="test_model")
    db = make_mock_db()
    db.get = AsyncMock(return_value=model)

    async def stamp_version(obj, *_args, **_kwargs):
        if hasattr(obj, "version_number"):
            obj.id = uuid.uuid4()
            obj.created_at = NOW

    db.refresh = AsyncMock(side_effect=stamp_version)
    remote = GitRemote(url="https://example.invalid/repo.git", token="secret-marker")
    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(db)),
        patch("src.api.versions._consistent_snapshot", new=AsyncMock(return_value={"model": {"canvas_layout": {}}})),
        patch("src.api.versions.audit", new=AsyncMock()),
        patch("src.api.versions._prune_old_versions", new=AsyncMock()),
        patch("src.api.versions.git_target", new=AsyncMock(return_value=(remote, "project"))),
        patch("src.api.versions.asyncio.to_thread", new=AsyncMock(side_effect=GitError(["git", "push"], 128, "Authentication failed secret-marker"))),
        patch("shared.model_snapshot.yaml_serialiser.snapshot_to_yaml", return_value="model: {}"),
    ):
        response = await client.post(f"{PREFIX}/versions", json={"summary": "saved"})
    assert response.status_code == 200
    assert response.json()["git_save_status"] == "failure"
    assert response.json()["git_save_error"] == "credentials_rejected"
    assert model.deployed_version_id is None
    assert db.commit.await_count == 2  # metadata first, Git outcome second
    assert "secret-marker" not in response.text + caplog.text


@pytest.mark.asyncio
async def test_git_save_preserves_persona_parameter_overrides(client):
    import yaml

    model = make_model(slug="test_model")
    db = make_mock_db()
    db.get = AsyncMock(return_value=model)
    filters = {"@period": {"from": "2026-01-01", "to": "2026-12-31"}, "@code": " 001 "}
    snapshot = {
        "model": {"id": str(TEST_MODEL_ID), "slug": "test_model"},
        "personas": [{"slug": "sales", "default_filters": filters}],
        "model_parameters": [
            {"name": "@period", "param_type": "date_range"},
            {"name": "@code", "param_type": "string"},
        ],
    }

    async def stamp_version(obj, *_args, **_kwargs):
        if hasattr(obj, "version_number"):
            obj.id = uuid.uuid4()
            obj.created_at = NOW

    db.refresh = AsyncMock(side_effect=stamp_version)
    remote = GitRemote(url="https://example.invalid/repo.git")
    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(db)),
        patch("src.api.versions._consistent_snapshot", new=AsyncMock(return_value=snapshot)),
        patch("src.api.versions.audit", new=AsyncMock()),
        patch("src.api.versions._prune_old_versions", new=AsyncMock()),
        patch("src.api.versions.git_target", new=AsyncMock(return_value=(remote, "project"))),
        patch("src.api.versions.asyncio.to_thread", new=AsyncMock(return_value="commit-sha")) as git_commit,
    ):
        response = await client.post(f"{PREFIX}/versions", json={"summary": "saved"})

    assert response.status_code == 200, response.text
    assert response.json()["git_save_status"] == "success"
    doc = yaml.safe_load(git_commit.await_args.kwargs["model_yaml"])
    assert doc["personas"][0]["filters"] == filters


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, "period", "source_binding", "calculated_field"])
async def test_git_save_reports_the_yaml_failure_without_losing_the_saved_version(client, reason):
    """Guard for Bug-14776."""
    model = make_model(slug="test_model")
    db = make_mock_db()
    db.get = AsyncMock(return_value=model)
    snapshot = {
        "model": {"id": str(TEST_MODEL_ID), "canvas_layout": {}},
        "require_persona": True,
        "row_security_rules": [{"name": "Region", "predicate_expression": "dimension_equals('region', 'EU')"}],
        "kpis": [{"name": "Target", "target_type": "static", "target_value": "9007199254740993"}],
        "aggregates": [{"name": "private_materialisation"}],
        "hierarchies": [{
            "name": "Transaction period", "type": "explicit",
            "date_config": {
                "source_attribute_id": str(uuid.uuid4()),
                "source_attribute_source": "user_defined_attribute",
            },
            "levels": [],
        }],
    }
    if reason is None:
        snapshot["model"]["slug"] = "test_model"
        table_id, column_id = str(uuid.uuid4()), str(uuid.uuid4())
        snapshot["tables"] = [{"id": table_id, "alias": "orders", "physical_name": "orders"}]
        snapshot["columns"] = [{"id": column_id, "model_table_id": table_id, "column_name": "order_date", "data_type": "date"}]
        snapshot["user_defined_attributes"] = [{
            "id": snapshot["hierarchies"][0]["date_config"]["source_attribute_id"],
            "table_id": table_id, "name": "effective_date", "expression": 'CAST("order_date" AS DATE)',
            "output_data_type": "date", "validated": True,
        }]

    elif reason == "source_binding":
        snapshot["hierarchies"] = []
        snapshot["tables"] = [{"id": str(uuid.uuid4()), "source_id": str(uuid.uuid4())}]
        snapshot["data_sources"] = []
    elif reason == "calculated_field":
        snapshot["hierarchies"] = []
        snapshot["dimensions"] = [{
            "name": "net", "user_defined_attribute_id": str(uuid.uuid4()),
        }]

    async def stamp_version(obj, *_args, **_kwargs):
        if hasattr(obj, "version_number"):
            obj.id = uuid.uuid4()
            obj.created_at = NOW

    db.refresh = AsyncMock(side_effect=stamp_version)
    remote = GitRemote(url="https://example.invalid/repo.git")
    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(db)),
        patch("src.api.versions._consistent_snapshot", new=AsyncMock(return_value=snapshot)),
        patch("src.api.versions.audit", new=AsyncMock()),
        patch("src.api.versions._prune_old_versions", new=AsyncMock()),
        patch("src.api.versions.git_target", new=AsyncMock(return_value=(remote, "project"))),
        patch("src.api.versions.asyncio.to_thread", new=AsyncMock()) as git_commit,
    ):
        response = await client.post(f"{PREFIX}/versions", json={"summary": "saved"})
    assert response.status_code == 200
    if reason is None:
        from shared.model_snapshot.yaml_deserialiser import parse_model_yaml

        assert response.json()["git_save_status"] == "success"
        assert response.json()["git_save_error"] is None
        git_commit.assert_awaited_once()
        model_yaml = git_commit.await_args.kwargs["model_yaml"]
        assert git_commit.await_args.kwargs["version_id"] == uuid.UUID(response.json()["id"])
        history = yaml.safe_load(model_yaml)["git_history"]
        assert history["require_persona"] is True
        assert history["row_security_rules"] == snapshot["row_security_rules"]
        assert history["kpis"][0]["target_value"] == "9007199254740993"
        assert "private_materialisation" not in model_yaml
        restored = parse_model_yaml(model_yaml)
        assert restored["hierarchies"][0]["date_config"]["source_attribute_id"] == restored["user_defined_attributes"][0]["id"]
        assert len(restored["uda_column_refs"]) == 1
    else:
        assert response.json()["git_save_status"] == "failure"
        assert response.json()["git_save_error"] == {
            "period": "yaml_period_date_unsupported",
            "source_binding": "yaml_source_binding_unsupported",
            "calculated_field": "yaml_model_unsupported",
        }[reason]
        git_commit.assert_not_awaited()
    assert db.commit.await_count == 2


@pytest.mark.asyncio
async def test_outcome_write_failure_does_not_raise_after_metadata_commit():
    db = make_mock_db()
    db.execute = AsyncMock(side_effect=RuntimeError("database unavailable"))
    db.rollback = AsyncMock(side_effect=RuntimeError("database unavailable"))
    assert await _record_git_outcome(db, uuid.uuid4(), "save", "failure", "remote_unavailable", model_id=uuid.uuid4()) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,code", [
    (GitError(["git", "clone"], 128, "remote unavailable secret-marker"), "remote_unavailable"),
    (GitError(["git", "push"], 128, "Authentication failed secret-marker"), "credentials_rejected"),
    (GitConflictError(["git", "push"], 1, "rejected secret-marker"), "concurrent_push"),
])
async def test_failed_retry_reports_safe_code_without_changing_version_or_pointer(client, caplog, failure, code):
    caplog.set_level(logging.WARNING)
    model, version = make_model(slug="test_model"), _version()
    model.deployed_version_id = version.id
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda cls, _id: model if cls is Model else version)
    db.execute.return_value.scalar_one_or_none.return_value = version
    remote = GitRemote(url="https://example.invalid/repo.git", token="secret-marker")
    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(db)),
        patch("src.api.versions.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.versions.git_target", new=AsyncMock(return_value=(remote, "project"))),
        patch("src.api.versions.asyncio.to_thread", new=AsyncMock(side_effect=failure)),
        patch("shared.model_snapshot.yaml_serialiser.snapshot_to_yaml", return_value="model: {}"),
    ):
        response = await client.post(f"{PREFIX}/versions/{version.id}/git-sync/retry", json={"operation": "save"})

    assert response.status_code == 200
    assert response.json()["git_save_status"] == "failure"
    assert response.json()["git_save_error"] == code
    assert response.json()["is_deployed"] is True
    assert model.deployed_version_id == version.id
    # Bug-10482: attempt claim, then outcome; no version/deploy mutation.
    assert db.commit.await_count == 2
    assert "secret-marker" not in response.text + caplog.text


@pytest.mark.asyncio
async def test_retry_success_and_not_configured_are_explicit(client):
    model, version = make_model(slug="test_model", require_persona=True), _version()
    version.snapshot_json["model"]["slug"] = model.slug
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda cls, _id: model if cls is Model else version)
    db.execute.return_value.scalar_one_or_none.return_value = version
    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(db)),
        patch("src.api.versions.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.versions.git_target", new=AsyncMock(return_value=None)),
    ):
        unconfigured = await client.post(f"{PREFIX}/versions/{version.id}/git-sync/retry", json={"operation": "save"})
    assert unconfigured.status_code == 200
    assert unconfigured.json()["git_save_status"] == "not_configured"

    remote = GitRemote(url="https://example.invalid/repo.git")
    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(db)),
        patch("src.api.versions.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.versions.git_target", new=AsyncMock(return_value=(remote, "project"))),
        patch("src.api.versions.asyncio.to_thread", new=AsyncMock(return_value="sha")) as git_push,
    ):
        synced = await client.post(f"{PREFIX}/versions/{version.id}/git-sync/retry", json={"operation": "save"})
    assert synced.status_code == 200
    assert synced.json()["git_save_status"] == "success"
    artifact = yaml.safe_load(git_push.await_args.kwargs["model_yaml"])
    assert "require_persona" not in artifact.get("git_history", {})
    assert model.deployed_version_id is None


@pytest.mark.asyncio
async def test_retry_requires_modeler_and_current_deploy_for_tag(client):
    version = _version(save_status="success")
    with _rbac_role("viewer"):
        denied = await client.post(f"{PREFIX}/versions/{version.id}/git-sync/retry", json={"operation": "save"})
    assert denied.status_code == 403

    model = make_model(slug="test_model")  # another/no deployed version
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda cls, _id: model if cls is Model else version)
    db.execute.return_value.scalar_one_or_none.return_value = version
    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(db)),
        patch("src.api.versions.acquire_model_definition_lock", new=AsyncMock()),
    ):
        stale = await client.post(f"{PREFIX}/versions/{version.id}/git-sync/retry", json={"operation": "deploy"})
    assert stale.status_code == 409
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_limit_refuses_fourth_attempt_before_git(client):
    version = _version()
    version.git_save_attempts = 3
    model = make_model(slug="test_model")
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda cls, _id: model if cls is Model else version)
    db.execute.return_value.scalar_one_or_none.return_value = version
    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(db)),
        patch("src.api.versions.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.versions.git_target", new=AsyncMock()) as target,
    ):
        response = await client.post(f"{PREFIX}/versions/{version.id}/git-sync/retry", json={"operation": "save"})
    assert response.status_code == 409
    target.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_configured_fourth_retry_completes_successfully(client, monkeypatch):
    """GIT_SYNC_RETRY_LIMIT is a setting: raised to 5, a fourth attempt passes
    the limit check and completes successfully."""
    from shared.config.settings import get_settings

    monkeypatch.setattr(get_settings(), "GIT_SYNC_RETRY_LIMIT", 5)
    version = _version()
    version.git_save_attempts = 3
    model = make_model(slug="test_model")
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda cls, _id: model if cls is Model else version)
    db.execute.return_value.scalar_one_or_none.return_value = version
    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(db)),
        patch("src.api.versions.acquire_model_definition_lock", new=AsyncMock()),
        patch("src.api.versions.git_target", new=AsyncMock(return_value=(GitRemote(url="https://example.invalid/repo.git"), "project"))),
        patch("src.api.versions.asyncio.to_thread", new=AsyncMock(return_value="pushed-sha")),
        patch("shared.model_snapshot.yaml_serialiser.snapshot_to_yaml", return_value="model: {}"),
    ):
        response = await client.post(f"{PREFIX}/versions/{version.id}/git-sync/retry", json={"operation": "save"})
    assert response.status_code == 200, response.text
    assert response.json()["git_save_status"] == "success"
    assert response.json()["git_save_attempts"] == 4
    assert response.json()["git_sync_attempt_limit"] == 5
    assert response.json()["git_save_error"] is None
    assert db.commit.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("newer_exists", [True, False])
async def test_bug_10476_10482_retry_commits_before_push_and_keeps_branch_for_old_versions(
    client, newer_exists,
):
    """Bug-10482: the attempt is claimed and committed (releasing the model lock)
    before the network push. Bug-10476: when a newer version exists the retry
    tags the old version without moving the branch."""
    model, version = make_model(slug="test_model"), _version()
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda cls, _id: model if cls is Model else version)
    exists = MagicMock()
    exists.scalar_one_or_none.return_value = version
    exists.scalar_one.return_value = newer_exists
    db.execute = AsyncMock(return_value=exists)
    events = []
    db.commit = AsyncMock(side_effect=lambda: events.append("commit"))

    async def push(fn, **kwargs):
        events.append(("push", kwargs["update_branch"]))
        return "sha"

    async def lock(_db, _model_id):
        assert _model_id == model.id
        events.append("lock")

    remote = GitRemote(url="https://example.invalid/repo.git")
    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(db)),
        patch("src.api.versions.acquire_model_definition_lock", new=AsyncMock(side_effect=lock)),
        patch("src.api.versions.git_target", new=AsyncMock(return_value=(remote, "project"))),
        patch("src.api.versions.asyncio.to_thread", new=AsyncMock(side_effect=push)),
        patch("shared.model_snapshot.yaml_serialiser.snapshot_to_yaml", return_value="model: {}"),
    ):
        response = await client.post(f"{PREFIX}/versions/{version.id}/git-sync/retry", json={"operation": "save"})

    assert response.status_code == 200
    assert response.json()["git_save_status"] == "success"
    assert events == ["lock", "lock", "commit", ("push", not newer_exists), "lock", "commit"]
