"""DR-04 (Bug-10263): published KPI visibility resolves lineage from the deployed snapshot.

``GET /kpis?deployed_only=true`` serves each KPI's definition from the deployed
snapshot. For a field-restricted persona it then checks the KPI's lineage. The
names in a served expression are the deployed names, so resolving them against
the live draft hid an authorized KPI as soon as a referenced measure or
time dimension was renamed or deleted in the draft. Restrictions stay keyed by
stable id, so a genuinely denied field still withholds the KPI.
"""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from shared.db.models import KPI, Dimension, Measure, Model, ModelVersion
from .result_fakes import FakeResult

from .conftest import (
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,  # noqa: F401 -- pytest fixture
    make_mock_db,
    make_model,
    routed_execute,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/kpis"

KPI_ID = uuid.uuid4()
VERSION_ID = uuid.uuid4()
REVENUE_ID = uuid.uuid4()
ORDER_DATE_ID = uuid.uuid4()
OTHER_ID = uuid.uuid4()


def _live_kpi():
    return KPI(
        id=KPI_ID,
        model_id=TEST_MODEL_ID,
        name="Revenue Health",
        kpi_type="simple_measure",
        expression="measure('revenue')",
        direction="higher_is_better",
        target_type="static",
        target_value=100.0,
        certification_status="certified",
        owner_user_id="owner@acme.com",
        is_deployed=True,
        deployed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        calc_agg_mode="automatic",
        carry_forward=False,
        trend_period="month",
        trend_threshold=0.01,
        trend_sparkline_periods=12,
        null_display_value="N/A",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def _snapshot(*, dimensions=None):
    return {
        "schema_version": 1,
        "measures": [{"id": str(REVENUE_ID), "name": "revenue"}],
        "dimensions": dimensions if dimensions is not None else [
            {"id": str(ORDER_DATE_ID), "name": "order_date"},
        ],
        "kpis": [{
            "id": str(KPI_ID),
            "model_id": str(TEST_MODEL_ID),
            "name": "Revenue Health",
            "kpi_type": "simple_measure",
            "expression": "measure('revenue')",
            "time_dimension_id": str(ORDER_DATE_ID),
            "direction": "higher_is_better",
            "target_type": "static",
            "target_value": 100.0,
        }],
    }


def _db(*, snapshot, live_measures, live_dimensions, deploy_epoch=3):
    model = make_model()
    model.deployed_version_id = VERSION_ID
    model.deploy_epoch = deploy_epoch
    version = types.SimpleNamespace(id=VERSION_ID, model_id=TEST_MODEL_ID, snapshot_json=snapshot)

    async def _get(cls, _id):
        return {Model: model, ModelVersion: version}.get(cls)

    db = make_mock_db()
    db.get = AsyncMock(side_effect=_get)
    db.execute = AsyncMock(side_effect=routed_execute(
        kpis=[_live_kpi()], measures=live_measures, dimensions=live_dimensions,
    ))
    return db


def _persona(*, measures=(REVENUE_ID,), dimensions=(ORDER_DATE_ID,)):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        included_measure_ids=[str(m) for m in measures],
        included_dimension_ids=[str(d) for d in dimensions],
    )


async def _list(client, db, persona, *, router_allowed=None, router_error=None):  # noqa: F811
    """Owner's 14.4b router verdict replaces this fixture's lineage check."""
    async def router_probe(**kw):
        if router_error is not None:
            raise router_error
        allowed = router_allowed if router_allowed is not None else (
            persona is None or str(REVENUE_ID) in persona.included_measure_ids
        )
        return [allowed] * len(kw["statements"])

    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=persona)),
        patch("src.api.kpis.probe_binds_batch", new=AsyncMock(side_effect=router_probe)),
        patch("src.api.kpis._kpi_policy_fingerprint", new=AsyncMock(return_value="policy")),
    ):
        return await client.get(f"{PREFIX}?deployed_only=true")


def _renamed_draft():
    return dict(
        live_measures=[Measure(id=REVENUE_ID, model_id=TEST_MODEL_ID, name="revenue_draft")],
        live_dimensions=[Dimension(id=ORDER_DATE_ID, model_id=TEST_MODEL_ID, name="order_date_draft")],
    )


@pytest.mark.asyncio
async def test_draft_rename_keeps_published_kpi_visible(client):  # noqa: F811
    resp = await _list(client, _db(snapshot=_snapshot(), **_renamed_draft()), _persona())
    assert resp.status_code == 200
    assert [k["id"] for k in resp.json()] == [str(KPI_ID)]


@pytest.mark.asyncio
async def test_draft_delete_keeps_published_kpi_visible(client):  # noqa: F811
    db = _db(snapshot=_snapshot(), live_measures=[], live_dimensions=[])
    resp = await _list(client, db, _persona())
    assert resp.status_code == 200
    assert [k["id"] for k in resp.json()] == [str(KPI_ID)]


@pytest.mark.asyncio
async def test_denied_measure_still_withholds(client):  # noqa: F811
    resp = await _list(
        client, _db(snapshot=_snapshot(), **_renamed_draft()), _persona(measures=(OTHER_ID,)),
    )
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_denied_time_dimension_still_withholds(client):  # noqa: F811
    """Owner's 14.4b binds SQL; an unused time dimension adds no SQL leg."""
    resp = await _list(
        client, _db(snapshot=_snapshot(), **_renamed_draft()), _persona(dimensions=(OTHER_ID,)),
    )
    assert resp.status_code == 200
    assert [k["id"] for k in resp.json()] == [str(KPI_ID)]


@pytest.mark.asyncio
async def test_unrestricted_caller_sees_published_kpi(client):  # noqa: F811
    resp = await _list(client, _db(snapshot=_snapshot(), **_renamed_draft()), None)
    assert resp.status_code == 200
    assert [k["id"] for k in resp.json()] == [str(KPI_ID)]


@pytest.mark.asyncio
async def test_deployed_parent_ignores_new_live_child_but_fails_on_missing_snapshot_child(client):  # noqa: F811
    from src.api.kpis import _kpi_visibility_rows
    from src.kpi_deploy_resolver import _SNAPSHOT_CACHE

    parent = _live_kpi()
    parent.kpi_type = "composite"
    child_a_id, child_b_id, draft_child_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    def child(kpi_id, name, *, parent_id):
        return KPI(
            id=kpi_id, model_id=TEST_MODEL_ID, name=name,
            kpi_type="simple_measure", expression="measure('revenue')",
            parent_kpi_id=parent_id, is_deployed=True,
            certification_status="certified", updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )

    child_a = child(child_a_id, "Child A", parent_id=parent.id)
    child_b = child(child_b_id, "Child B", parent_id=parent.id)
    draft_child = child(draft_child_id, "Draft Child", parent_id=parent.id)

    snapshot = _snapshot()
    parent_snapshot = dict(snapshot["kpis"][0], kpi_type="composite")
    child_a_snapshot = dict(parent_snapshot, id=str(child_a_id), name="Child A",
                            kpi_type="simple_measure", parent_kpi_id=str(parent.id))
    child_b_snapshot = dict(parent_snapshot, id=str(child_b_id), name="Child B",
                            kpi_type="simple_measure", parent_kpi_id=str(parent.id))
    snapshot["kpis"] = [parent_snapshot, child_a_snapshot, child_b_snapshot]
    version_id = uuid.uuid4()
    model = make_model()
    model.deployed_version_id = version_id
    model.deploy_epoch = 31
    version = types.SimpleNamespace(
        id=version_id, model_id=TEST_MODEL_ID, snapshot_json=snapshot,
    )

    async def evaluate_visibility(live_rows):
        _SNAPSHOT_CACHE.clear()
        db = make_mock_db()
        async def get_row(cls, _row_id):
            return version if cls is ModelVersion else model
        db.get = AsyncMock(side_effect=get_row)
        db.execute = AsyncMock(return_value=FakeResult(live_rows))
        with (
            patch("src.api.kpis._kpi_served_rows", new=AsyncMock(return_value=None)),
            patch("src.api.kpis._kpi_measure_rows", new=AsyncMock(return_value=[])),
        ):
            return (await _kpi_visibility_rows(db, model))[0]

    with_draft = await evaluate_visibility([parent, child_a, child_b, draft_child])
    assert parent.id in with_draft
    assert draft_child_id not in with_draft

    missing_required_child = await evaluate_visibility([parent, child_a])
    assert parent.id not in missing_required_child


async def test_personaless_deployed_kpi_requires_the_router_bind_proof(client):  # noqa: F811
    """Bug-11942: full translation metadata cannot authorize a synthetic goal."""
    from src.api import kpis

    kpis._KPI_VISIBILITY_CACHE.clear()
    denied = await _list(client, _db(snapshot=_snapshot(), **_renamed_draft()), None,
                         router_allowed=False)
    assert denied.status_code == 200
    assert denied.json() == []
    kpis._KPI_VISIBILITY_CACHE.clear()
    allowed = await _list(client, _db(snapshot=_snapshot(), **_renamed_draft()), None,
                          router_allowed=True)
    assert allowed.status_code == 200
    assert [item["id"] for item in allowed.json()] == [str(KPI_ID)]


@pytest.mark.asyncio
async def test_transient_bind_proof_failure_is_not_cached_and_recovers(client):  # noqa: F811
    """A 503 is unavailable, not a negative verdict persisted until eviction."""
    from fastapi import HTTPException
    from src.api import kpis

    kpis._KPI_VISIBILITY_CACHE.clear()
    db = _db(snapshot=_snapshot(), **_renamed_draft())
    failed = await _list(
        client, db, None,
        router_error=HTTPException(status_code=503, detail="router unavailable"),
    )
    assert failed.status_code == 503
    assert not kpis._KPI_VISIBILITY_CACHE

    recovered = await _list(client, db, None, router_allowed=True)
    assert recovered.status_code == 200
    assert [item["id"] for item in recovered.json()] == [str(KPI_ID)]


@pytest.mark.asyncio
async def test_cross_model_kpi_reproves_foreign_access_on_each_consumption(client):  # noqa: F811
    """Foreign deployments/grants are not represented by the home-model key."""
    from src.api import kpis

    snapshot = _snapshot()
    snapshot["measures"][0]["measure_type"] = "composite"
    kpis._KPI_VISIBILITY_CACHE.clear()
    allowed = await _list(client, _db(snapshot=snapshot, **_renamed_draft()), None,
                          router_allowed=True)
    assert [item["id"] for item in allowed.json()] == [str(KPI_ID)]
    denied = await _list(client, _db(snapshot=snapshot, **_renamed_draft()), None,
                         router_allowed=False)
    assert denied.json() == []
    assert not kpis._KPI_VISIBILITY_CACHE


@pytest.mark.asyncio
async def test_malformed_snapshot_lineage_fails_closed(client):  # noqa: F811
    db = _db(snapshot=_snapshot(dimensions=[{"id": str(ORDER_DATE_ID)}]),
             deploy_epoch=4, **_renamed_draft())
    resp = await _list(client, db, _persona())
    assert resp.status_code == 409
    assert "DEPLOYED_SNAPSHOT_INVALID" in resp.json()["detail"]
