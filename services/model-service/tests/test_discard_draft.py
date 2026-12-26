"""
Unit tests for the pending-change surface and draft-discard endpoints
(G-013-01 / Bug-9171).

Two endpoints:

  GET  /pending-changes  — partitions changes into ``unsaved`` (draft vs latest
                           saved) and ``saved_undeployed`` (latest saved vs
                           deployed), reusing ``consistent_snapshot`` +
                           ``diff_snapshots``.
  POST /discard-draft    — resets live/draft state to the latest saved version
                           via ``rehydrate_into_live`` WITHOUT appending a
                           version or moving the deploy pointer (a draft-only
                           reset; the served snapshot is untouched).
"""
from __future__ import annotations

import types
import uuid

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,
    make_mock_db,
    make_model,
    routed_execute,
)

pytestmark = pytest.mark.unit

# F-021-04: the zero-binding bootstrap-admin grant is removed; versions.py
# _ensure_model_access now admits ONLY a caller that holds a binding. These
# pending-changes/discard tests exercise endpoint behaviour, so declare an
# authorizing binding for the ``user_access_bindings`` lookup (the RBAC deny
# path is covered by the dedicated binding-only RBAC tests).
_AUTHZ_BINDING = types.SimpleNamespace(role="admin", model_id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}"


def _snapshot(measures: list[dict] | None = None) -> dict:
    return {
        "schema_version": 1,
        "model": {"id": str(TEST_MODEL_ID)},
        "tables": [],
        "columns": [],
        "measures": measures or [],
        "dimensions": [],
        "joins": [],
        "hierarchies": [],
        "aggregates": [],
    }


def _version(
    version_id: uuid.UUID,
    number: int,
    snapshot: dict | None = None,
    snapshot_unavailable: bool = False,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=version_id,
        model_id=TEST_MODEL_ID,
        version_number=number,
        summary=None,
        snapshot_json=snapshot if snapshot is not None else _snapshot(),
        snapshot_unavailable=snapshot_unavailable,
        created_at=NOW,
        created_by="user@example.com",
    )


# ---------------------------------------------------------------------------
# GET /pending-changes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pending_changes_partitions_unsaved_and_saved_undeployed(client):
    """The two change sets are computed independently:

      unsaved          = latest saved (v2)  ->  live/draft
      saved_undeployed = deployed (v1)       ->  latest saved (v2)

    A measure added only in the DRAFT shows under ``unsaved`` and NOT under
    ``saved_undeployed``; a measure added in v2 (saved, not deployed) shows under
    ``saved_undeployed`` and NOT under ``unsaved``.
    """
    v1_id = uuid.uuid4()
    v2_id = uuid.uuid4()
    model = make_model()
    model.deployed_version_id = v1_id

    # v1 (deployed): no measures. v2 (latest saved): adds "saved_measure".
    v1 = _version(v1_id, 1, _snapshot(measures=[]))
    v2 = _version(
        v2_id, 2, _snapshot(measures=[{"id": "m-saved", "slug": "saved_measure"}])
    )
    # live/draft: v2 plus an unsaved "draft_measure".
    live = _snapshot(
        measures=[
            {"id": "m-saved", "slug": "saved_measure"},
            {"id": "m-draft", "slug": "draft_measure"},
        ]
    )

    mock_db = make_mock_db()
    # _ensure_model_access -> Model; deployed lookup -> v1 (tenant_db.get).
    mock_db.get = AsyncMock(side_effect=[model, v1])
    # The latest-saved SELECT is the only FROM model_versions query in this route.
    mock_db.execute = AsyncMock(side_effect=routed_execute(user_access_bindings=[_AUTHZ_BINDING], model_versions=[v2]))

    async def _live_snapshot(*_a, **_k):
        return live

    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions._consistent_snapshot", _live_snapshot),
    ):
        resp = await client.get(f"{PREFIX}/pending-changes")

    assert resp.status_code == 200, resp.text
    body = resp.json()

    # unsaved: draft added "draft_measure" on top of the saved v2.
    assert body["unsaved"]["base_version"] == 2
    assert body["unsaved"]["base_version_unavailable"] is False
    unsaved_measures = body["unsaved"]["diff"]["measures"]
    assert [m["slug"] for m in unsaved_measures["added"]] == ["draft_measure"]
    assert unsaved_measures["removed"] == []

    # saved_undeployed: v2 added "saved_measure" over the deployed v1.
    assert body["saved_undeployed"]["deployed_version"] == 1
    assert body["saved_undeployed"]["saved_version"] == 2
    su_measures = body["saved_undeployed"]["diff"]["measures"]
    assert [m["slug"] for m in su_measures["added"]] == ["saved_measure"]
    # The draft-only measure must NOT leak into the saved-vs-deployed set.
    assert all(m["slug"] != "draft_measure" for m in su_measures["added"])


@pytest.mark.asyncio
async def test_pending_changes_never_saved_shows_whole_draft_as_unsaved(client):
    """A model with no saved version reports the entire draft as unsaved and an
    empty saved_undeployed set."""
    model = make_model()
    model.deployed_version_id = None

    live = _snapshot(measures=[{"id": "m1", "slug": "only_measure"}])

    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=[model])
    mock_db.execute = AsyncMock(side_effect=routed_execute(user_access_bindings=[_AUTHZ_BINDING], model_versions=[]))

    async def _live_snapshot(*_a, **_k):
        return live

    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions._consistent_snapshot", _live_snapshot),
    ):
        resp = await client.get(f"{PREFIX}/pending-changes")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["unsaved"]["base_version"] is None
    assert [m["slug"] for m in body["unsaved"]["diff"]["measures"]["added"]] == [
        "only_measure"
    ]
    assert body["saved_undeployed"]["saved_version"] is None
    assert body["saved_undeployed"]["diff"] == {}


@pytest.mark.asyncio
async def test_pending_changes_ignores_legacy_join_tokens_in_saved_version(client):
    """Bug-11511: Discard rehydrates live from a join-orientation-normalised copy
    of the saved snapshot. A saved version still carrying a legacy token
    (join_type=many_to_one) must not show a phantom unsaved join change against
    the normalised live draft (join_type=left, cardinality=many_to_one)."""
    v1_id = uuid.uuid4()
    model = make_model()
    model.deployed_version_id = None
    saved = _snapshot()
    saved["joins"] = [{"id": "j1", "join_type": "many_to_one", "cardinality": None}]
    v1 = _version(v1_id, 1, saved)
    live = _snapshot()
    live["joins"] = [{"id": "j1", "join_type": "left", "cardinality": "many_to_one"}]

    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=[model])
    mock_db.execute = AsyncMock(side_effect=routed_execute(user_access_bindings=[_AUTHZ_BINDING], model_versions=[v1]))

    async def _live_snapshot(*_a, **_k):
        return live

    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions._consistent_snapshot", _live_snapshot),
    ):
        resp = await client.get(f"{PREFIX}/pending-changes")

    assert resp.status_code == 200, resp.text
    assert resp.json()["unsaved"]["diff"]["joins"] == {
        "added": [], "removed": [], "changed": []
    }
    # The stored historical snapshot is not modified.
    assert v1.snapshot_json["joins"][0]["join_type"] == "many_to_one"


# ---------------------------------------------------------------------------
# POST /discard-draft
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_discard_draft_resets_to_latest_saved_without_version_or_pointer(
    client,
):
    """discard-draft rehydrates the latest saved snapshot into live with the
    definition-only flags, and must NOT append a ModelVersion or move the deploy
    pointer (a draft-only reset — the served snapshot is untouched)."""
    v2_id = uuid.uuid4()
    model = make_model()
    model.deployed_version_id = None
    epoch_before = model.deploy_epoch  # G-013-01 challenger: guard no epoch bump

    v2 = _version(v2_id, 2)

    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=[model])
    mock_db.execute = AsyncMock(side_effect=routed_execute(user_access_bindings=[_AUTHZ_BINDING], model_versions=[v2]))
    added: list = []
    orig_add = mock_db.add

    def _add(obj):
        added.append(obj)
        return orig_add(obj)

    mock_db.add = MagicMock(side_effect=_add)

    captured: dict = {}

    async def _capturing_rehydrate(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return None

    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions.rehydrate_into_live", new=_capturing_rehydrate),
    ):
        resp = await client.post(f"{PREFIX}/discard-draft")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "status": "ok", "restored_to_version": 2, "join_types_note": None,
        "restore_warnings": [],
    }

    # Rehydrated the LATEST SAVED snapshot, definition-only, keeping the
    # model's current slug.
    assert captured["args"][1] == {
        **v2.snapshot_json, "model": {**v2.snapshot_json["model"], "slug": model.slug},
    }
    assert captured["kwargs"]["restore_governance"] is False
    # F006: the model version carries an immutable pinned copy of any shared
    # program; discarding one model must not rewrite the project recipe row.
    assert captured["kwargs"]["restore_shared_calculations"] is False
    assert captured["kwargs"]["preserve_aggregates"] is True
    assert captured["kwargs"]["preserve_pockets"] is True

    # Draft-only: no new version row appended, deploy pointer unchanged.
    from shared.db.models import ModelVersion

    assert not any(isinstance(o, ModelVersion) for o in added)
    assert model.deployed_version_id is None
    # Draft discard must NEVER bump the deploy epoch that gates multi-replica
    # cache/serving (serve-safety); the endpoint touches no epoch machinery.
    assert model.deploy_epoch == epoch_before


@pytest.mark.asyncio
async def test_discard_draft_reports_inferred_join_types(client):
    """Bug-11710: discarding to a version saved with legacy join tokens gives
    the draft inferred join types; the response tells the modeller to check
    them before saving and deploying, and the deploy pointer stays put."""
    v2_id = uuid.uuid4()
    model = make_model()
    model.deployed_version_id = None
    v2 = _version(v2_id, 2)
    v2.snapshot_json["joins"] = [
        {"id": "j1", "join_type": "one_to_many", "cardinality": None}
    ]

    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=[model])
    mock_db.execute = AsyncMock(side_effect=routed_execute(user_access_bindings=[_AUTHZ_BINDING], model_versions=[v2]))

    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions.rehydrate_into_live", new=AsyncMock()),
    ):
        resp = await client.post(f"{PREFIX}/discard-draft")

    assert resp.status_code == 200, resp.text
    assert "Check the join types" in resp.json()["join_types_note"]
    assert model.deployed_version_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("deploy_during_lock", [False, True])
async def test_discard_refuses_deployed_state_read_under_lock(client, deploy_during_lock):
    """Bug-12088: a deploy racing the first model read cannot bypass refusal."""
    model = make_model()
    deployed_id = uuid.uuid4()
    model.deployed_version_id = None if deploy_during_lock else deployed_id
    version = _version(uuid.uuid4(), 2)
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = AsyncMock(side_effect=routed_execute(
        user_access_bindings=[_AUTHZ_BINDING], model_versions=[version],
    ))

    async def refresh_under_lock(row, fields):
        assert row is model and "deployed_version_id" in fields
        model.deployed_version_id = deployed_id

    mock_db.refresh = AsyncMock(side_effect=refresh_under_lock)
    rehydrate = AsyncMock()
    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions.rehydrate_into_live", rehydrate),
    ):
        response = await client.post(f"{PREFIX}/discard-draft")
    assert response.status_code == 409, response.text
    assert "Undeploy" in response.json()["detail"]
    rehydrate.assert_not_awaited()
    mock_db.refresh.assert_awaited_once()
    mock_db.commit.assert_not_awaited()
    assert model.deployed_version_id == deployed_id


@pytest.mark.asyncio
async def test_discard_draft_409_when_no_saved_version(client):
    """With nothing saved there is no baseline to discard to → 409, and the
    rehydrator is never called."""
    model = make_model()
    model.deployed_version_id = None

    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=[model])
    mock_db.execute = AsyncMock(side_effect=routed_execute(user_access_bindings=[_AUTHZ_BINDING], model_versions=[]))

    rehydrate = AsyncMock()
    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions.rehydrate_into_live", new=rehydrate),
    ):
        resp = await client.post(f"{PREFIX}/discard-draft")

    assert resp.status_code == 409
    assert "no saved version" in resp.json()["detail"].lower()
    rehydrate.assert_not_called()


@pytest.mark.asyncio
async def test_discard_draft_409_when_latest_saved_is_placeholder(client):
    """An imported-placeholder latest version has no restorable shape → 409."""
    v2_id = uuid.uuid4()
    model = make_model()
    model.deployed_version_id = None
    placeholder = _version(v2_id, 2, snapshot={}, snapshot_unavailable=True)

    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=[model])
    mock_db.execute = AsyncMock(
        side_effect=routed_execute(user_access_bindings=[_AUTHZ_BINDING], model_versions=[placeholder])
    )

    rehydrate = AsyncMock()
    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions.rehydrate_into_live", new=rehydrate),
    ):
        resp = await client.post(f"{PREFIX}/discard-draft")

    assert resp.status_code == 409
    assert "shape" in resp.json()["detail"].lower()
    rehydrate.assert_not_called()


_CONNECTION_ID = uuid.uuid4()
_SOURCE_ID = uuid.uuid4()


def _saved_source(change: str | None) -> list[dict]:
    """The latest saved version's sources, differing from live by ``change``."""
    row = {
        "id": str(_SOURCE_ID), "project_connection_id": str(_CONNECTION_ID),
        "source_type": "bigquery", "display_name": "Benchmark",
        "default_schema": "tpcds", "config": {"project": "demo"},
    }
    if change == "removed":
        return []
    if change == "connection":
        row["project_connection_id"] = str(uuid.uuid4())
    elif change == "schema":
        row["default_schema"] = "other"
    elif change == "config":
        row["config"] = {"project": "other"}
    sources = [row]
    if change == "added":
        sources.append({**row, "id": str(uuid.uuid4())})
    return sources


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant_locked,change,expected", [
    (True, None, 200),
    (True, "connection", 403),
    (True, "schema", 403),
    (True, "config", 403),
    (True, "added", 403),
    (True, "removed", 403),
    (False, "connection", 200),
])
async def test_discard_respects_the_demo_source_lock(client, monkeypatch, tenant_locked, change, expected):
    """A locked demo tenant cannot change a model's source bindings by
    restoring a saved version; an unchanged binding, or another tenant,
    restores normally."""
    from .conftest import TEST_TENANT

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", TEST_TENANT if tenant_locked else "another-tenant")
    model = make_model()
    model.deployed_version_id = None
    saved = _snapshot()
    saved["data_sources"] = _saved_source(change)
    live_source = types.SimpleNamespace(
        id=_SOURCE_ID, project_connection_id=_CONNECTION_ID,
        default_schema="tpcds", config={"project": "demo"},
    )
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=[model])
    mock_db.execute = AsyncMock(side_effect=routed_execute(
        user_access_bindings=[_AUTHZ_BINDING], model_versions=[_version(uuid.uuid4(), 2, saved)],
        data_sources=[live_source],
    ))
    rehydrate = AsyncMock()
    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions.rehydrate_into_live", new=rehydrate),
    ):
        resp = await client.post(f"{PREFIX}/discard-draft")

    assert resp.status_code == expected, resp.text
    if expected == 403:
        assert "fixed and read-only" in resp.json()["detail"]
        rehydrate.assert_not_awaited()
        mock_db.commit.assert_not_awaited()
    else:
        rehydrate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("live_target", [False, True])
async def test_discard_to_deployed_restores_the_deployed_version_only(client, live_target):
    """Discarding to the deployed version restores that version, not the latest
    saved one, keeps the materialised tables serving, appends no version, moves
    neither the deploy pointer nor the epoch, and is audited. A draft whose
    target connections differ from the deployed version is refused before any
    write."""
    deployed_id = uuid.uuid4()
    model = make_model()
    model.deployed_version_id = deployed_id
    epoch_before = model.deploy_epoch
    deployed = _version(deployed_id, 1, _snapshot(measures=[{"id": "m1", "slug": "deployed"}]))
    target = types.SimpleNamespace(
        id=uuid.uuid4(), project_connection_id=uuid.uuid4(), target_type="postgresql", config={},
    )
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = AsyncMock(side_effect=routed_execute(
        user_access_bindings=[_AUTHZ_BINDING], model_versions=[deployed],
        data_targets=[target] if live_target else [],
    ))
    rehydrate, audit = AsyncMock(), AsyncMock()
    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions.rehydrate_into_live", new=rehydrate),
        patch("src.api.versions.audit_required", new=audit),
    ):
        resp = await client.post(f"{PREFIX}/discard-draft", json={"to": "deployed"})

    assert model.deployed_version_id == deployed_id
    assert model.deploy_epoch == epoch_before
    if live_target:
        assert resp.status_code == 409, resp.text
        assert "connections differ from the deployed version" in resp.json()["detail"]
        rehydrate.assert_not_awaited()
        mock_db.commit.assert_not_awaited()
        return
    assert resp.status_code == 200, resp.text
    assert resp.json()["restored_to_version"] == 1
    assert rehydrate.await_args.args[1] == {
        **deployed.snapshot_json, "model": {**deployed.snapshot_json["model"], "slug": model.slug},
    }
    assert rehydrate.await_args.kwargs["keep_serving_artifacts"] is True
    assert rehydrate.await_args.kwargs["restore_governance"] is False
    assert audit.await_args.kwargs["action"] == "model.discard_draft"
    assert audit.await_args.kwargs["detail"] == {"restored_to_version": 1, "discarded_to": "deployed"}
    from shared.db.models import ModelVersion

    assert not any(isinstance(call.args[0], ModelVersion) for call in mock_db.add.call_args_list)
    mock_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_discard_to_deployed_409_when_nothing_is_deployed(client):
    model = make_model()
    model.deployed_version_id = None
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = AsyncMock(side_effect=routed_execute(
        user_access_bindings=[_AUTHZ_BINDING], model_versions=[_version(uuid.uuid4(), 2)],
    ))
    rehydrate = AsyncMock()
    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions.rehydrate_into_live", new=rehydrate),
    ):
        resp = await client.post(f"{PREFIX}/discard-draft", json={"to": "deployed"})

    assert resp.status_code == 409
    assert "no deployed version" in resp.json()["detail"]
    rehydrate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("to", ["saved", "deployed"])
async def test_discard_refuses_a_version_other_than_the_confirmed_one(client, to):
    """Bug-18299: v3 became the target after the user confirmed v2, so nothing
    is restored; confirming v3 goes ahead."""
    target = _version(uuid.uuid4(), 3)
    model = make_model()
    model.deployed_version_id = target.id if to == "deployed" else None
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = AsyncMock(side_effect=routed_execute(
        user_access_bindings=[_AUTHZ_BINDING], model_versions=[target],
    ))
    rehydrate = AsyncMock()
    with (
        patch("src.api.versions.get_tenant_db", async_gen_from(mock_db)),
        patch("src.api.versions.rehydrate_into_live", new=rehydrate),
        patch("src.api.versions.audit_required", new=AsyncMock()),
    ):
        stale = await client.post(f"{PREFIX}/discard-draft", json={"to": to, "expected_version": 2})
        assert stale.status_code == 409, stale.text
        assert "is now v3, not v2" in stale.json()["detail"]
        rehydrate.assert_not_awaited()
        mock_db.commit.assert_not_awaited()

        current = await client.post(f"{PREFIX}/discard-draft", json={"to": to, "expected_version": 3})
    assert current.status_code == 200, current.text
    assert current.json()["restored_to_version"] == 3
