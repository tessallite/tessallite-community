"""Tests for model-versioning remediation bugs (7146, 7150, 7151, 7140).

Bug-7151: deploy fails closed on empty/malformed/missing snapshots.
Bug-7150: save uses advisory lock to prevent mixed-time snapshots.
Bug-7146: revert stale-marks preserved aggregates.
Bug-7140: deploy/undeploy/revert bump deploy_epoch for cache invalidation.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.db.models import Model, ModelVersion

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    TEST_TENANT,
    bound_model_session,
    client,
    make_mock_db,
    make_model,
    routed_execute,
)

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize("builder_type", ["topN", "filter"])
async def test_saved_list_queries_rebuild_without_overriding_measure_defaults(builder_type):
    """Generated definitions rebuild on Save; authored SQL remains untouched.

    The draft snapshot includes the publication metadata required on Save
    (Bug-17686, Bug-17698, Bug-17711). Numeric default-aggregation behavior
    is exercised through the router and real PostgreSQL in the named-set
    integration suite (Bug-11952).
    """
    from contextlib import asynccontextmanager
    from copy import deepcopy
    import sqlglot
    from sqlglot import exp
    from src.api import named_sets, versions

    db = make_mock_db()
    db.get = AsyncMock(return_value=make_model(slug="sales", require_persona=True))
    definition = {
        "type": builder_type, "entity": "region", "measure": "amount", "count": 1,
        "conditions": [{"field": "amount", "operator": ">", "value": 90}],
        "saved_query": 'SELECT region FROM sales GROUP BY region ORDER BY SUM(amount) DESC LIMIT 1',
    }
    authored = {"type": "sql_query", "query": 'SELECT region FROM sales',
                "saved_query": 'SELECT region FROM sales LIMIT 7'}
    snapshot = {
        "named_sets": [
            {
                "id": str(uuid.uuid4()),
                "certification_status": "draft",
                "builder_definition": builder_definition,
            }
            for builder_definition in (definition, authored)
        ],
    }

    @asynccontextmanager
    async def read_session(_tenant):
        yield db

    with (
        patch("shared.model_snapshot.consistent_read.consistent_read_session", read_session),
        patch("shared.model_snapshot.serialiser.snapshot_model", AsyncMock(return_value=deepcopy(snapshot))),
        patch.object(named_sets, "_resolve_dim_name", AsyncMock(return_value="region")),
        patch.object(named_sets, "_resolve_measures", AsyncMock(return_value={"amount": '"amount"'})),
    ):
        saved = await versions._consistent_snapshot("test", TEST_MODEL_ID)
    assert saved["require_persona"] is True
    assert saved["named_sets"][1]["builder_definition"] == authored
    tree = sqlglot.parse_one(saved["named_sets"][0]["builder_definition"]["saved_query"], read="postgres")
    assert [item.name for item in tree.expressions] == ["region"]
    assert not list(tree.find_all(exp.AggFunc))
    assert tree.args["group"].expressions[0].name == "region"
    assert tree.args["order" if builder_type == "topN" else "having"]
    assert "SUM(amount)" in definition["saved_query"]
    db.commit.assert_not_awaited()
    # The deployed preview executes exactly its saved statement; it must not
    # rebuild from draft metadata. Retains the original Bug-11926 assertion.
    execute = AsyncMock(return_value={"rows": [{"region": "B", "amount": 100}]})
    with (
        patch.object(named_sets, "_build_refresh_sql", AsyncMock(side_effect=AssertionError("draft read"))),
        patch.object(named_sets, "_execute_via_router", execute),
    ):
        items, _, warnings, *_ = await named_sets._preview_from_builder(
            saved["named_sets"][0]["builder_definition"], None, TEST_MODEL_ID,
            "sales", "token", db, use_saved_query=True, sql_membership=True,
        )
    assert not warnings
    assert [item["key"] for item in items] == ["B"]
    assert execute.await_args.args[1] == saved["named_sets"][0]["builder_definition"]["saved_query"]
    db.commit.assert_not_awaited()


PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}"


def _valid_snapshot() -> dict:
    """Minimal valid snapshot with semantic content."""
    table_id = str(uuid.uuid4())
    return {
        "schema_version": 3,
        "model": {"id": str(TEST_MODEL_ID)},
        "tables": [{"id": table_id, "model_id": str(TEST_MODEL_ID)}],
        "columns": [{"id": str(uuid.uuid4()), "model_table_id": table_id}],
        "measures": [],
        "dimensions": [{"id": str(uuid.uuid4()), "name": "country"}],
        "hierarchies": [],
    }


def _version(version_id: uuid.UUID, number: int, snapshot=None) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=version_id,
        model_id=TEST_MODEL_ID,
        version_number=number,
        summary=None,
        snapshot_json=snapshot if snapshot is not None else _valid_snapshot(),
        created_at=NOW,
        created_by="user@example.com",
    )


async def _rehydrate_noop(*_args, **_kwargs):
    return None


# -----------------------------------------------------------------------
# Bug-7151: deploy fails closed on empty/malformed/missing snapshots
# -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_deploy_rejects_empty_snapshot(client):
    """Bug-7151: deploying a version with an empty snapshot (no measures,
    no dimensions, no columns) must return 409, not silently fall back to
    mutable live metadata."""
    v_id = uuid.uuid4()
    model = make_model()
    mock_db = make_mock_db()

    empty_snap = {"schema_version": 3, "model": {}, "measures": [], "dimensions": [], "columns": []}
    ver = _version(v_id, 1, snapshot=empty_snap)

    mock_db.get = AsyncMock(side_effect=lambda owner, _key, **_kwargs:
        model if owner.__name__ == "Model" else ver if owner.__name__ == "ModelVersion" else None)
    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(
            f"{PREFIX}/deploy",
            json={"version_id": str(v_id)},
        )

    assert resp.status_code == 409
    assert "empty snapshot" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_deploy_rejects_malformed_snapshot(client):
    """Bug-7151: deploying a version with a non-dict snapshot must return 409."""
    v_id = uuid.uuid4()
    model = make_model()
    mock_db = make_mock_db()

    ver = _version(v_id, 1, snapshot="not-a-dict")
    mock_db.get = AsyncMock(side_effect=lambda owner, _key, **_kwargs:
        model if owner.__name__ == "Model" else ver if owner.__name__ == "ModelVersion" else None)

    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(
            f"{PREFIX}/deploy",
            json={"version_id": str(v_id)},
        )

    assert resp.status_code == 409
    assert "malformed" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_deploy_rejects_snapshot_without_schema_version(client):
    """Bug-7151: deploying a version with no schema_version must return 409."""
    v_id = uuid.uuid4()
    model = make_model()
    mock_db = make_mock_db()

    no_sv_snap = {"model": {}, "measures": [{"id": str(uuid.uuid4())}]}
    ver = _version(v_id, 1, snapshot=no_sv_snap)
    mock_db.get = AsyncMock(side_effect=lambda owner, _key, **_kwargs:
        model if owner.__name__ == "Model" else ver if owner.__name__ == "ModelVersion" else None)

    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(
            f"{PREFIX}/deploy",
            json={"version_id": str(v_id)},
        )

    assert resp.status_code == 409
    assert "schema_version" in resp.json()["detail"].lower()


def test_deploy_and_install_require_compatible_shared_keys():
    from fastapi import HTTPException

    from shared.model_snapshot.import_contracts import SnapshotSchemaError
    from shared.model_snapshot.preflight import validate_snapshot_values
    from src.api.versions import _validate_snapshot_for_deploy

    snapshot = _valid_snapshot()
    identity = {"id": str(uuid.uuid4()), "name": "Customer", "bindings": []}
    snapshot.update(conformed_dimensions=[identity], fact_groups=[], columns=[], dimensions=[], measures=[])
    for name, data_type in (("Orders", "integer"), ("Returns", "bigint")):
        group_id, column_id, dimension_id = (str(uuid.uuid4()) for _ in range(3))
        table_id = snapshot["tables"][0]["id"]
        snapshot["columns"].append({
            "id": column_id, "column_name": name, "model_table_id": table_id, "data_type": data_type,
        })
        snapshot["dimensions"].append({"id": dimension_id, "name": name, "source_column_id": column_id})
        snapshot["fact_groups"].append({
            "id": group_id, "name": name, "table_bindings": [{"model_table_id": table_id}],
        })
        identity["bindings"].append({
            "id": str(uuid.uuid4()), "model_id": snapshot["model"]["id"], "fact_group_id": group_id,
            "dimension_id": dimension_id, "conformed_dimension_id": identity["id"],
        })

    version = uuid.uuid4()
    validate_snapshot_values(snapshot)
    _validate_snapshot_for_deploy(snapshot, version, 1)
    snapshot["columns"][1]["data_type"] = "text"
    with pytest.raises(SnapshotSchemaError, match="incompatible key types"):
        validate_snapshot_values(snapshot)
    with pytest.raises(HTTPException) as refusal:
        _validate_snapshot_for_deploy(snapshot, version, 1)
    assert refusal.value.status_code == 409
    assert "incompatible key types" in refusal.value.detail


def _unresolved_reference(kind: str) -> dict:
    snapshot = _valid_snapshot()
    if kind == "kpi":
        snapshot["kpis"] = [{
            "id": str(uuid.uuid4()), "name": "Margin", "expression": 'kpi("Missing") - literal(1)',
        }]
    elif kind == "kpi_cycle":
        snapshot["kpis"] = [
            {"id": str(uuid.uuid4()), "name": "A", "expression": 'kpi("B")'},
            {"id": str(uuid.uuid4()), "name": "B", "expression": 'kpi("A")'},
        ]
    else:
        snapshot["fact_groups"] = [{"id": str(uuid.uuid4()), "name": "Sales"}]
        snapshot["conformed_dimensions"] = [{
            "id": str(uuid.uuid4()), "name": "customer", "display_name": "Customer",
            "bindings": [{"id": str(uuid.uuid4()), "fact_group_id": snapshot["fact_groups"][0]["id"]}],
        }]
    return snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,named", [
    ("kpi", "KPI 'Margin' refers to KPI 'Missing'"),
    ("kpi_cycle", "KPI references form a cycle"),
    ("shared_dimension", "shared dimension 'Customer' in fact group 'Sales' cannot be resolved"),
])
async def test_deploy_refuses_a_reference_the_version_cannot_resolve(client, kind, named):
    """Bug-14219: a KPI reference or a shared-dimension binding that the
    version cannot resolve is refused before publication, by name."""
    v_id = uuid.uuid4()
    model = make_model()
    mock_db = make_mock_db()
    ver = _version(v_id, 1, snapshot=_unresolved_reference(kind))
    mock_db.get = AsyncMock(side_effect=lambda owner, _key, **_kwargs:
        model if owner.__name__ == "Model" else ver if owner.__name__ == "ModelVersion" else None)

    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(f"{PREFIX}/deploy", json={"version_id": str(v_id)})

    assert resp.status_code == 409, resp.text
    assert named in resp.json()["detail"]
    assert model.deployed_version_id is None
    mock_db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("deployment", ["unchecked", "unchanged", "source_locked", "another_version"])
async def test_deploy_respects_observed_deployment(client, monkeypatch, deployment):
    """A version with valid semantic content should deploy successfully."""
    v_id = uuid.uuid4()
    model = make_model()
    published_id = uuid.uuid4()
    model.deployed_version_id = published_id
    mock_db = make_mock_db()

    ver = _version(v_id, 1, snapshot=_valid_snapshot())
    mock_db.get = AsyncMock(side_effect=lambda owner, _key, **_kwargs:
        model if owner.__name__ == "Model" else ver if owner.__name__ == "ModelVersion" else None)
    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", TEST_TENANT)

    current_id = published_id
    if deployment == "another_version":
        current_id = uuid.uuid4()

        async def refresh_deployment(*_args):
            model.deployed_version_id = current_id

        mock_db.refresh = refresh_deployment

    payload = {"version_id": str(v_id)}
    if deployment != "unchecked":
        payload["expected_deployment"] = {
            "demo_source_locked": deployment != "source_locked",
            "deployed_version_id": str(published_id),
        }

    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(f"{PREFIX}/deploy", json=payload)

    if deployment in {"source_locked", "another_version"}:
        assert resp.status_code == 409
        assert model.deployed_version_id == current_id
        mock_db.commit.assert_not_awaited()
        return
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert model.deployed_version_id == v_id


@pytest.mark.asyncio
async def test_deploy_latest_rejects_empty_snapshot(client):
    """Bug-7151: deploying latest with an empty snapshot must return 409."""
    model = make_model()
    mock_db = make_mock_db()

    empty_snap = {"schema_version": 3, "model": {}, "measures": [], "dimensions": [], "columns": []}
    ver = _version(uuid.uuid4(), 1, snapshot=empty_snap)

    execute_result = MagicMock()
    execute_result.scalar_one_or_none.return_value = ver
    mock_db.execute = AsyncMock(return_value=execute_result)
    mock_db.get = AsyncMock(return_value=model)

    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(
            f"{PREFIX}/deploy",
            json={},
        )

    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_deploy_latest_skips_snapshot_unavailable_placeholder(client):
    """Bug-6295: deploy-latest must NOT resolve an imported placeholder version
    (snapshot_unavailable=True, snapshot_json={}). The version-selection query
    must carry a snapshot_unavailable guard so the highest AUTHENTIC version is
    chosen. Capture the compiled SELECT and assert the guard is present."""
    model = make_model()
    mock_db = make_mock_db()

    captured: list[str] = []
    authentic = _version(uuid.uuid4(), 8, snapshot=_valid_snapshot())

    async def _execute(stmt, *args, **kwargs):
        try:
            captured.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
        except Exception:
            captured.append(str(stmt))
        result = MagicMock()
        # Simulate the guarded query returning the authentic version only.
        result.scalar_one_or_none.return_value = authentic
        return result

    mock_db.execute = _execute
    mock_db.get = AsyncMock(return_value=model)

    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(f"{PREFIX}/deploy", json={})

    assert resp.status_code == 200, f"deploy failed: {resp.json()}"
    # The version-selection query must exclude placeholder rows.
    select_sql = [c for c in captured if "model_versions" in c and "snapshot_unavailable" in c]
    assert select_sql, (
        "deploy-latest version query must guard on snapshot_unavailable so an "
        "imported placeholder is never deployed"
    )


@pytest.mark.asyncio
async def test_deploy_latest_no_authentic_version_fails_closed(client):
    """Bug-6295: a model with ONLY imported placeholder history (no authentic
    version) must fail deploy-latest with a clear 400, not deploy a {} snapshot."""
    model = make_model()
    mock_db = make_mock_db()

    execute_result = MagicMock()
    # The guarded query finds no authentic version.
    execute_result.scalar_one_or_none.return_value = None
    mock_db.execute = AsyncMock(return_value=execute_result)
    mock_db.get = AsyncMock(return_value=model)

    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(f"{PREFIX}/deploy", json={})

    assert resp.status_code == 400
    assert "deployable" in resp.json()["detail"].lower()


# -----------------------------------------------------------------------
# Bug-7150: save uses advisory lock for point-in-time consistency
# -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_save_acquires_advisory_lock(client):
    """Bug-7150: the Save endpoint must acquire a PostgreSQL advisory lock
    before snapshotting to prevent concurrent edits from producing a
    mixed-time snapshot."""
    model = make_model()
    mock_db = make_mock_db()

    mock_db.get = AsyncMock(return_value=model)

    # Track all execute calls to verify the advisory lock.
    execute_calls = []
    default_result = MagicMock()
    default_result.scalar_one_or_none.return_value = None
    default_result.scalars.return_value.all.return_value = []

    async def _tracking_execute(*args, **kwargs):
        execute_calls.append(args)
        return default_result

    mock_db.execute = AsyncMock(side_effect=_tracking_execute)

    # The Save endpoint calls db.refresh(version) after commit to read
    # back the DB-generated id/created_at. We need the refresh to set
    # these attributes on the ModelVersion object that was added.
    added_objects = []
    original_add = mock_db.add

    def _tracking_add(obj):
        added_objects.append(obj)
        return original_add(obj)

    mock_db.add = MagicMock(side_effect=_tracking_add)

    async def _mock_refresh(obj, *args, **kwargs):
        # Simulate DB refresh: populate fields that have defaults. opus5 finding 5
        # also refreshes model.deployed_version_id under the lock (attr list arg).
        if hasattr(obj, 'version_number'):
            if obj.id is None:
                obj.id = uuid.uuid4()
            if obj.created_at is None:
                obj.created_at = NOW

    mock_db.refresh = AsyncMock(side_effect=_mock_refresh)

    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)),
        patch("src.api.versions._consistent_snapshot", new_callable=AsyncMock, return_value=_valid_snapshot()),
    ):
        resp = await client.post(
            f"{PREFIX}/versions",
            json={"summary": "test"},
        )

    assert resp.status_code == 200, f"Save failed: {resp.json()}"

    # The endpoint acquires the advisory lock for the Save transaction and
    # again for the post-commit _record_git_outcome bookkeeping transaction (Bug-11381).
    lock_calls = [
        c for c in execute_calls
        if len(c) > 0 and hasattr(c[0], 'text')
        and 'pg_advisory_xact_lock' in str(getattr(c[0], 'text', ''))
    ]
    assert len(lock_calls) == 2, (
        f"Expected two advisory lock calls (Save + post-commit Git outcome), got {len(lock_calls)}. "
        f"All calls: {[str(getattr(c[0], 'text', c[0]))[:80] for c in execute_calls]}"
    )


# -----------------------------------------------------------------------
# Derived-grain §7.6.2: deploy serialises verification + epoch/pointer under a
# per-model advisory lock so a lost concurrent deploy cannot leave evidence the
# router trust predicate would wrongly accept.
# -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_deploy_acquires_advisory_lock_and_rereads_epoch(client):
    """Deploy must take the per-model advisory lock and reread the model row
    (epoch) under it before bumping/staging evidence (spec §7.6.2)."""
    v_id = uuid.uuid4()
    model = make_model()
    model.deploy_epoch = 5
    mock_db = make_mock_db()

    ver = _version(v_id, 1, snapshot=_valid_snapshot())
    mock_db.get = AsyncMock(side_effect=lambda owner, _key, **_kwargs:
        model if owner.__name__ == "Model" else ver if owner.__name__ == "ModelVersion" else None)

    execute_calls = []
    default_result = MagicMock()
    default_result.scalar_one_or_none.return_value = None
    default_result.scalars.return_value.all.return_value = []
    default_result.first.return_value = None

    async def _tracking_execute(*args, **kwargs):
        execute_calls.append(args)
        return default_result

    mock_db.execute = AsyncMock(side_effect=_tracking_execute)
    mock_db.refresh = AsyncMock()

    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(f"{PREFIX}/deploy", json={"version_id": str(v_id)})

    assert resp.status_code == 200
    # Advisory lock acquired for the Deploy transaction and again for the
    # post-commit _record_git_outcome bookkeeping transaction (Bug-11381).
    lock_calls = [
        c for c in execute_calls
        if len(c) > 0 and 'pg_advisory_xact_lock' in str(getattr(c[0], 'text', ''))
    ]
    assert len(lock_calls) == 2
    # The model row is reread under the lock before the epoch is bumped.
    mock_db.refresh.assert_awaited()
    assert model.deploy_epoch == 6


@pytest.mark.asyncio
async def test_undeploy_acquires_advisory_lock(client):
    """Undeploy clears the pointer + bumps the epoch, so it serialises against
    deploy/revert under the per-model advisory lock (spec §7.6.2)."""
    model = make_model()
    model.deployed_version_id = uuid.uuid4()
    model.deploy_epoch = 3
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.refresh = AsyncMock()

    execute_calls = []

    async def _tracking_execute(*args, **kwargs):
        execute_calls.append(args)
        r = MagicMock()
        r.scalar_one_or_none.return_value = None
        r.scalars.return_value.all.return_value = []
        return r

    mock_db.execute = AsyncMock(side_effect=_tracking_execute)

    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(f"{PREFIX}/undeploy")

    assert resp.status_code == 200
    lock_calls = [
        c for c in execute_calls
        if len(c) > 0 and 'pg_advisory_xact_lock' in str(getattr(c[0], 'text', ''))
    ]
    assert len(lock_calls) == 1
    assert model.deploy_epoch == 4


# -----------------------------------------------------------------------
# Bug-7140: deploy/undeploy/revert bump deploy_epoch
# -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_deploy_bumps_epoch(client):
    """Bug-7140: deploy must bump deploy_epoch for multi-replica cache key."""
    v_id = uuid.uuid4()
    model = make_model()
    model.deploy_epoch = 5
    mock_db = make_mock_db()

    ver = _version(v_id, 1, snapshot=_valid_snapshot())
    mock_db.get = AsyncMock(side_effect=lambda owner, _key, **_kwargs:
        model if owner.__name__ == "Model" else ver if owner.__name__ == "ModelVersion" else None)

    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(
            f"{PREFIX}/deploy",
            json={"version_id": str(v_id)},
        )

    assert resp.status_code == 200
    assert model.deploy_epoch == 6


@pytest.mark.asyncio
async def test_undeploy_bumps_epoch(client):
    """Bug-7140: undeploy must bump deploy_epoch."""
    model = make_model()
    model.deployed_version_id = uuid.uuid4()
    model.deploy_epoch = 3
    mock_db = make_mock_db()

    mock_db.get = AsyncMock(return_value=model)

    with patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)):
        resp = await client.post(f"{PREFIX}/undeploy")

    assert resp.status_code == 200
    assert model.deploy_epoch == 4


@pytest.mark.asyncio
async def test_revert_bumps_epoch(client):
    """Bug-7140: revert must bump deploy_epoch regardless of deploy state."""
    v3_id = uuid.uuid4()
    model = make_model()
    model.deployed_version_id = uuid.uuid4()
    model.deploy_epoch = 7

    previous = _version(model.deployed_version_id, 2)
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=lambda owner, key, **_kwargs:
        model if owner is Model else previous if owner is ModelVersion and key == previous.id else None)
    mock_db.execute = AsyncMock(side_effect=routed_execute(
        selected_rows={ModelVersion: [_version(v3_id, 3)]}, fallback=mock_db.execute,
    ))

    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)),
        patch("src.api.versions.rehydrate_into_live", new=_rehydrate_noop),
    ):
        resp = await client.post(
            f"{PREFIX}/versions/{v3_id}/revert",
            json={"confirm": str(v3_id)},
        )

    assert resp.status_code == 200
    assert model.deploy_epoch == 8


@pytest.mark.asyncio
async def test_revert_undeployed_bumps_epoch(client):
    """Bug-7140: revert on an undeployed model still bumps epoch."""
    v3_id = uuid.uuid4()
    model = make_model()
    assert model.deployed_version_id is None
    model.deploy_epoch = 0

    mock_db = make_mock_db()
    mock_db.get = AsyncMock(return_value=model)
    mock_db.execute = AsyncMock(side_effect=routed_execute(
        selected_rows={ModelVersion: [_version(v3_id, 3)]}, fallback=mock_db.execute,
    ))

    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)),
        patch("src.api.versions.rehydrate_into_live", new=_rehydrate_noop),
    ):
        resp = await client.post(
            f"{PREFIX}/versions/{v3_id}/revert",
            json={"confirm": str(v3_id)},
        )

    assert resp.status_code == 200
    assert model.deploy_epoch == 1


# -----------------------------------------------------------------------
# Bug-7906: revert is restore-as-new-version, never delete-history (DATA LOSS)
# -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_revert_appends_version_with_current_slug_and_preserves_history(client):
    """The published restore keeps the connection name and appends to history."""
    v3_id = uuid.uuid4()
    reverted_snapshot = _valid_snapshot()
    reverted_snapshot["model"]["slug"] = "historical_model"
    model = make_model()
    model.deployed_version_id = uuid.uuid4()
    model.deploy_epoch = 4
    live_governance = {
        "personas": [], "data_tags": [],
        "persona_tag_restrictions": [], "row_security_rules": [],
    }

    previous = _version(model.deployed_version_id, 2)
    mock_db = make_mock_db()
    mock_db.get = AsyncMock(side_effect=lambda owner, key, **_kwargs:
        model if owner is Model else previous if owner is ModelVersion and key == previous.id else None)
    mock_db.execute = AsyncMock(side_effect=routed_execute(
        selected_rows={ModelVersion: [_version(v3_id, 3, snapshot=reverted_snapshot)]}, fallback=mock_db.execute,
    ))

    added: list = []
    orig_add = mock_db.add

    def _tracking_add(obj):
        added.append(obj)
        return orig_add(obj)

    mock_db.add = MagicMock(side_effect=_tracking_add)

    with (
        patch("src.api.versions.get_tenant_db", bound_model_session(mock_db)),
        patch("src.api.versions.rehydrate_into_live", new=_rehydrate_noop),
        patch("shared.model_snapshot.serialiser.snapshot_governance", new=AsyncMock(return_value=live_governance)),
    ):
        resp = await client.post(
            f"{PREFIX}/versions/{v3_id}/revert",
            json={"confirm": str(v3_id)},
        )

    assert resp.status_code == 200, resp.json()

    # 1) No DELETE against model_versions was issued — history is preserved.
    executed_sql = [
        str(c.args[0]) for c in mock_db.execute.call_args_list if c.args
    ]
    assert not any(
        "DELETE" in s.upper() and "MODEL_VERSIONS" in s.upper()
        for s in executed_sql
    ), f"revert must not delete versions; executed: {executed_sql}"

    # 2) Exactly one new ModelVersion was appended, carrying the reverted-to
    #    snapshot, tagged as a revert of v3.
    new_versions = [o for o in added if isinstance(o, ModelVersion)]
    assert len(new_versions) == 1, f"expected 1 appended version, got {new_versions}"
    nv = new_versions[0]
    assert nv.snapshot_json == {
        **reverted_snapshot, **live_governance, "require_persona": False,
        "model": {**reverted_snapshot["model"], "slug": model.slug},
    }
    assert reverted_snapshot["model"]["slug"] == "historical_model"
    assert nv.model_id == TEST_MODEL_ID
    assert (nv.summary or "").lower().startswith("revert to v3")

    # 3) The deploy pointer follows to the NEW version, not the old v3 row.
    assert model.deployed_version_id == nv.id


# -----------------------------------------------------------------------
# Bug-7146: revert stale-marks preserved aggregates
# -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_validate_preserved_aggregates_stale_marks():
    """Bug-7146: _validate_preserved_aggregates must set is_stale=True on
    all surviving active aggregates when called with a snapshot, because the
    aggregate content was built against pre-revert definitions."""
    from shared.model_snapshot.rehydrator import _validate_preserved_aggregates

    model_id = uuid.uuid4()
    agg1_id = uuid.uuid4()
    agg2_id = uuid.uuid4()
    measure_id = uuid.uuid4()
    dim_name = "country"

    # Mock aggregates
    agg1 = types.SimpleNamespace(
        id=agg1_id,
        grain=[dim_name],
        is_stale=False,
    )
    agg2 = types.SimpleNamespace(
        id=agg2_id,
        grain=[dim_name],
        is_stale=False,
    )

    # Mock aggregate column
    agg_col = types.SimpleNamespace(
        aggregate_definition_id=agg1_id,
        measure_id=measure_id,
    )

    snapshot = {
        "measures": [{"id": str(measure_id), "name": "revenue", "expression": "SUM(amount)"}],
        "dimensions": [{"id": str(uuid.uuid4()), "name": dim_name}],
    }

    db = AsyncMock()

    # Simulate aggregate query
    agg_result = MagicMock()
    agg_result.scalars.return_value.all.return_value = [agg1, agg2]

    # Simulate aggregate column query
    agg_col_result = MagicMock()
    agg_col_result.scalars.return_value.all.return_value = [agg_col]

    call_count = [0]

    async def _mock_execute(stmt, *args, **kwargs):
        idx = call_count[0]
        call_count[0] += 1
        if idx == 0:
            return agg_result
        else:
            return agg_col_result

    db.execute = AsyncMock(side_effect=_mock_execute)

    # Whether each aggregate still fits the model is the shared validator's
    # rule; both aggregates here fit.
    with patch(
        "shared.semantic.model_validator.revalidate_aggregates",
        new_callable=AsyncMock,
        return_value=([], []),
    ):
        await _validate_preserved_aggregates(model_id, db, snapshot=snapshot)

    # Verify that update calls were made to set is_stale=True
    update_calls = [
        c for c in db.execute.call_args_list
        if hasattr(c.args[0], 'is_update') or 'update' in str(c.args[0]).lower()
    ]
    # At least two updates (one per aggregate) for stale-marking
    assert len(update_calls) >= 2, (
        f"Expected at least 2 stale-mark update calls, got {len(update_calls)}"
    )


# -----------------------------------------------------------------------
# Bug-7980 (F-013-06): Save's snapshot runs under REPEATABLE READ so a
# concurrent definition writer cannot be partially observed (no mixed version).
# -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_consistent_snapshot_uses_repeatable_read_and_is_read_only():
    """The Save snapshot must be taken in a dedicated REPEATABLE READ
    transaction. Under snapshot isolation every read observes ONE consistent
    committed point-in-time, so a concurrent writer that commits mid-snapshot is
    seen atomically (all or none) and never partially — the property that
    prevents an internally inconsistent (mixed-time) version. The snapshot is
    read-only: it must never commit the dedicated session.

    Bug-8380: the implementation moved to shared.model_snapshot.consistent_read;
    versions._consistent_snapshot is now an alias. The test patches the shared
    module's imports.
    """
    from shared.model_snapshot import consistent_read as _cr_mod

    captured: dict = {}
    fake_session = AsyncMock()
    fake_session.info = {}

    async def _connection(execution_options=None):
        # snapshot_model must not have run before isolation is established.
        captured["snapshot_called_before_isolation"] = captured.get("snapshot_ran", False)
        captured["exec_opts"] = execution_options

    fake_session.connection = _connection

    class _CM:
        async def __aenter__(self):
            return fake_session

        async def __aexit__(self, *exc):
            return False

    def _factory():
        return _CM()

    async def _snapshot_model(
        model_id, db, include_versions=False, include_aggregates=False
    ):
        captured["snapshot_ran"] = True
        captured["snapshot_session"] = db
        return {"schema_version": 3, "model": {"id": str(model_id)}}

    with (
        patch(
            "shared.model_snapshot.consistent_read.get_tenant_snapshot_session_factory",
            new=AsyncMock(return_value=_factory),
        ),
        patch(
            "shared.model_snapshot.consistent_read.snapshot_model",
            new=_snapshot_model,
        ),
    ):
        result = await _cr_mod.consistent_snapshot(TEST_TENANT, TEST_MODEL_ID)

    assert result["model"]["id"] == str(TEST_MODEL_ID)
    # Isolation was set to REPEATABLE READ before any snapshot read.
    assert captured["exec_opts"] == {"isolation_level": "REPEATABLE READ"}
    assert captured["snapshot_called_before_isolation"] is False
    # snapshot_model read from the dedicated isolated session, not a shared one.
    assert captured["snapshot_session"] is fake_session
    # Read-only: the dedicated snapshot session is never committed.
    fake_session.commit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["backing", "physical_column", "uda_expression", "caption", "population"])
async def test_publication_impact_uses_declared_dependencies_and_preserves_history(change, monkeypatch):
    """Bug-8753: real publication wiring is covered by the owned API witness;
    this guard pins direct/derived dependency decisions and annotation counts."""
    import copy
    from src.api.versions import _mark_model_change_affected_misses
    monkeypatch.setattr("shared.model_snapshot.serialiser.snapshot_governance", AsyncMock(return_value={}))
    old = {
        "tables": [{"id": "t", "physical_name": "payments", "source_id": "s"}],
        "columns": [{"id": "c", "model_table_id": "t", "column_name": "amount"}],
        "user_defined_attributes": [{"id": "u", "model_table_id": "t", "expression": "amount * 2"}],
        "uda_column_refs": [{"id": "r", "attribute_id": "u", "column_id": "c"}],
        "measures": [
            {"id": "base", "name": "revenue", "source_column_id": "c", "measure_type": "standard"},
            {"id": "calc", "name": "double_revenue", "measure_type": "calculated", "expression": 'measure("revenue") * 2'},
            {"id": "variant", "name": "previous_revenue", "variant_of_measure_id": "base", "variant_kind": "previous_period"},
            {"id": "udam", "name": "attribute_total", "user_defined_attribute_id": "u"},
        ],
        "dimensions": [],
    }
    if change == "population":
        # A dimension's column id is typed by its UUID column (Bug-13111).
        region_c = str(uuid.uuid5(uuid.NAMESPACE_OID, "region_c"))
        old["tables"].extend([{"id": "region"}, {"id": "other_fact"}])
        old["columns"].extend([{ "id": "other_c", "model_table_id": "other_fact", "column_name": "value"},
                               {"id": region_c, "model_table_id": "region", "column_name": "region_name"}])
        old["dimensions"] = [{"id": "shared_region", "name": "region_name", "source_column_id": region_c}]
        old["measures"].append({"id": "unrelated", "name": "other_total", "source_column_id": "other_c"})
        old["joins"] = [{"id": "j", "left_table_id": "t", "right_table_id": "region",
                         "join_type": "left", "population_participation": "preserve_base_rows"}]
        old["fact_groups"] = [{"id": "payments", "table_bindings": [{"model_table_id": "t"}, {"model_table_id": "region"}]},
                              {"id": "other", "table_bindings": [{"model_table_id": "other_fact"}, {"model_table_id": "region"}]}]
    selected = copy.deepcopy(old)
    if change == "population": selected["joins"][0].update(join_type="inner", population_participation="population_defining")
    elif change == "backing": selected["measures"][0]["source_column_id"] = "other"
    elif change == "physical_column": selected["columns"][0]["column_name"] = "new_amount"
    elif change == "uda_expression": selected["user_defined_attributes"][0]["expression"] = "amount * 3"
    else:
        selected["measures"][0].update(display_name="Revenue total", display_folder="New folder")
    history = [{"class_totals": {"build": 400, "repair": 0, "ineligible": 0},
                "occurrence_count": 400, "first_seen_at": NOW.isoformat(), "last_seen_at": NOW.isoformat()}]
    miss = types.SimpleNamespace(miss_reason="grain_missing", miss_reason_counts_json=history,
        occurrence_count=400, first_seen_at=NOW, last_seen_at=NOW,
        requested_measures=["revenue", "attribute_total"], requested_dimensions=[],
        query_fingerprint="f" * 64, persona_id=None)
    unrelated = types.SimpleNamespace(**vars(miss))
    unrelated.requested_measures = ["other_total"]
    shared_dimension = types.SimpleNamespace(**vars(miss))
    shared_dimension.requested_measures = []
    shared_dimension.requested_dimensions = ["region_name"]

    class DB:
        def __init__(self): self.names = None
        async def execute(self, statement):
            if self.names is None and statement.column_descriptions[0]["expr"] is ModelVersion.snapshot_json:
                return types.SimpleNamespace(scalar_one_or_none=lambda: old)
            from shared.db.models import RouteLog
            if any(column["expr"] is RouteLog.detail for column in statement.column_descriptions):
                return types.SimpleNamespace(all=lambda: [])
            # Bound name values are the decision under test. The real scoped
            # PostgreSQL selection is exercised by the public workflow.
            values = statement.compile().params.values()
            self.names = {value for value in values if isinstance(value, str)} - {str(TEST_MODEL_ID)}
            rows = [miss, unrelated, shared_dimension] if change == "population" else [miss]
            rows = [row for row in rows if self.names.intersection(
                [*row.requested_measures, *row.requested_dimensions])]
            return types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: rows))

    db = DB()
    await _mark_model_change_affected_misses(db, TEST_MODEL_ID, uuid.uuid4(), selected, new_version_id=uuid.uuid4(), new_epoch=1)
    if change == "caption":
        assert db.names is None
        assert miss.miss_reason == "grain_missing"
    else:
        expected = {"attribute_total"} if change == "uda_expression" else {"revenue", "double_revenue", "previous_revenue"}
        if change in {"physical_column", "population"}: expected.add("attribute_total")
        if change != "population":
            assert db.names == expected
        else:
            assert unrelated.miss_reason == shared_dimension.miss_reason == "grain_missing"
            assert unrelated.miss_reason_counts_json == shared_dimension.miss_reason_counts_json == history
        assert "model-change-affecting-the-query" in miss.miss_reason
    assert miss.miss_reason_counts_json == history
    assert miss.occurrence_count == 400
    assert miss.first_seen_at == miss.last_seen_at == NOW


@pytest.mark.asyncio
@pytest.mark.parametrize("trace", [
    {"default_aggregation_measure_ids": ["base"]},
    {"default_aggregation_measure_ids": []},
    None,
])
async def test_publication_default_change_requires_query_default_use_witness(trace, monkeypatch):
    """Bug-8753: explicit SUM and unavailable historical evidence do not prove
    that changing the measure's default affected this query."""
    from src.api.versions import _mark_model_change_affected_misses
    monkeypatch.setattr("shared.model_snapshot.serialiser.snapshot_governance", AsyncMock(return_value={}))

    old = {"measures": [{"id": "base", "name": "revenue", "default_agg": "sum"}]}
    selected = {"measures": [{"id": "base", "name": "revenue", "default_agg": "avg"}]}
    miss = types.SimpleNamespace(
        miss_reason="grain_missing", miss_reason_counts_json=None,
        requested_measures=["revenue"], requested_dimensions=[],
        query_fingerprint="f" * 64, persona_id=uuid.uuid4(),
        occurrence_count=4, first_seen_at=NOW, last_seen_at=NOW,
    )

    class DB:
        def __init__(self): self.calls = 0
        async def execute(self, statement):
            self.calls += 1
            if self.calls == 1:
                return types.SimpleNamespace(scalar_one_or_none=lambda: old)
            if self.calls == 2:
                assert TEST_MODEL_ID in statement.compile().params.values()
                return types.SimpleNamespace(all=lambda: [(miss.query_fingerprint, miss.persona_id, trace)])
            # Only a witnessed workload is selected and locked.
            values = statement.compile().params.values()
            assert miss.persona_id in values
            assert [miss.query_fingerprint] in values
            return types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [miss]))

    await _mark_model_change_affected_misses(DB(), TEST_MODEL_ID, uuid.uuid4(), selected, new_version_id=uuid.uuid4(), new_epoch=1)
    if trace and trace["default_aggregation_measure_ids"]:
        assert "model-change-affecting-the-query" in miss.miss_reason
    else:
        assert miss.miss_reason == "grain_missing"
    assert miss.occurrence_count == 4
    assert miss.first_seen_at == miss.last_seen_at == NOW


@pytest.mark.asyncio
@pytest.mark.parametrize("join_ids", [["edge"], [], None])
async def test_publication_optional_join_change_requires_actual_join_use(join_ids, monkeypatch):
    """Bug-8753: a changed optional edge affects its users, not a standalone
    workload over the same model or a row with unavailable historic evidence."""
    from src.api.versions import _mark_model_change_affected_misses
    monkeypatch.setattr("shared.model_snapshot.serialiser.snapshot_governance", AsyncMock(return_value={}))

    old = {"joins": [{"id": "edge", "left_table_id": "t", "right_table_id": "r",
                      "right_column_id": "region_code", "population_participation": "preserve_base_rows"}]}
    selected = {"joins": [{**old["joins"][0], "right_column_id": "region_manager"}]}
    miss = types.SimpleNamespace(
        miss_reason="grain_missing", miss_reason_counts_json=None,
        requested_measures=["revenue"], requested_dimensions=[],
        query_fingerprint="f" * 64, persona_id=None,
        occurrence_count=4, first_seen_at=NOW, last_seen_at=NOW,
    )

    class DB:
        def __init__(self): self.calls = 0
        async def execute(self, statement):
            self.calls += 1
            if self.calls == 1:
                return types.SimpleNamespace(scalar_one_or_none=lambda: old)
            if self.calls == 2:
                assert TEST_MODEL_ID in statement.compile().params.values()
                return types.SimpleNamespace(all=lambda: [(miss.query_fingerprint, miss.persona_id,
                                                           {"source_join_ids": join_ids})])
            assert [miss.query_fingerprint] in statement.compile().params.values()
            return types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [miss]))

    await _mark_model_change_affected_misses(DB(), TEST_MODEL_ID, uuid.uuid4(), selected, new_version_id=uuid.uuid4(), new_epoch=1)
    assert ("model-change-affecting-the-query" in miss.miss_reason) == bool(join_ids)
    assert miss.occurrence_count == 4
    assert miss.first_seen_at == miss.last_seen_at == NOW
