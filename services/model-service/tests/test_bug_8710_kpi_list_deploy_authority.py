"""Bug-8710: GET /kpis?deployed_only=true, at the route the Excel add-in calls.

The Excel task pane is an end-user BI transport, not an authoring surface, so it
now requests the PUBLISHED catalogue. Two properties have to hold at the route
for that to mean anything:

1. the definition served is the deployed snapshot's, not the live draft;
2. the authority is validated even when no live row survives the filters.

(2) is Bug-8712's sibling defect in this family: the resolver used to be guarded
by ``if deployed_only and kpis``, so a model with a missing or malformed deployed
snapshot returned HTTP 200 and an empty list whenever the live set was empty,
while the named-set family returned 409 for the same broken snapshot. A BI client
was told "this model has no KPIs" instead of being given a diagnosable failure,
and the two halves of one deploy authority disagreed about the same model.
"""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from shared.db.models import KPI, Model, ModelVersion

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

DEPLOYED_NAME = "Net Revenue"
DRAFT_NAME = "Net Revenue (rewrite in progress)"
DEPLOYED_EXPR = "measure('net_revenue')"
DRAFT_EXPR = "measure('gross_revenue') - measure('returns')"


def _live_kpi():
    return KPI(
        id=KPI_ID,
        model_id=TEST_MODEL_ID,
        name=DRAFT_NAME,
        kpi_type="simple_measure",
        expression=DRAFT_EXPR,
        direction="higher_is_better",
        target_type="static",
        target_value=100.0,
        certification_status="certified",
        owner_user_id="owner@acme.com",
        is_deployed=True,
        deployed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        # Columns whose values come from server defaults in a real session; the
        # response model requires them, so state them explicitly here.
        calc_agg_mode="automatic",
        carry_forward=False,
        trend_period="month",
        trend_threshold=0.01,
        trend_sparkline_periods=12,
        null_display_value="N/A",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def _snapshot_kpi():
    return {
        "id": str(KPI_ID),
        "model_id": str(TEST_MODEL_ID),
        "name": DEPLOYED_NAME,
        "kpi_type": "simple_measure",
        "expression": DEPLOYED_EXPR,
        "direction": "higher_is_better",
        "target_type": "static",
        "target_value": 100.0,
        # Governance in the snapshot must be ignored; the live row wins.
        "certification_status": "draft",
        "is_deployed": False,
        "owner_user_id": "stale@acme.com",
    }


def _deployed_model():
    model = make_model()
    model.deployed_version_id = VERSION_ID
    model.deploy_epoch = 2
    return model


def _version(kpi_rows):
    return types.SimpleNamespace(
        id=VERSION_ID,
        model_id=TEST_MODEL_ID,
        snapshot_json={
            "schema_version": 1,
            "measures": [{"id": str(uuid.uuid4()), "name": "net_revenue"}],
            "kpis": kpi_rows,
        },
    )


def _db(*, model, version, live_kpis, role=None):
    db = make_mock_db()
    async def get_row(cls, row_id):
        if cls is Model and row_id == TEST_MODEL_ID:
            return model
        if cls is ModelVersion and version is not None and row_id == version.id:
            return version
        if cls is KPI:
            return next((kpi for kpi in live_kpis if kpi.id == row_id), None)
        return None

    db.get = AsyncMock(side_effect=get_row)
    bindings = []
    if role is not None:
        bindings.append(types.SimpleNamespace(project_id=TEST_PROJECT_ID, model_id=TEST_MODEL_ID, role=role))
    db.execute = AsyncMock(side_effect=routed_execute(kpis=live_kpis, user_access_bindings=bindings))
    return db


async def _list(client, db, *, query: str):  # noqa: F811
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch(
            "src.api.kpis.resolve_effective_persona",
            new=AsyncMock(return_value=None),
        ),
        # The consumption route now proves persona-less definitions too.
        # This suite owns snapshot selection; assert the emitted proof uses
        # the deployed name rather than replacing the proof with a verdict.
        patch("src.api.kpis.probe_binds_batch", new=AsyncMock(
            side_effect=lambda **kw: ["net_revenue" in sql and "gross_revenue" not in sql
                                     for sql in kw["statements"]],
        )),
    ):
        return await client.get(f"{PREFIX}{query}")


@pytest.mark.asyncio
@pytest.mark.parametrize(("published", "role"), [(True, "viewer"), (False, "viewer"), (True, "modeler")])
async def test_consumption_catalogue_serves_the_deployed_definition(client, published, role):  # noqa: F811
    # Bug-9216: live publication independently gates the pinned definition.
    live = _live_kpi()
    live.is_deployed = published
    db = _db(
        model=_deployed_model(),
        version=_version([_snapshot_kpi()]),
        live_kpis=[live],
        role=role,
    )
    resp = await _list(client, db, query="?deployed_only=true")

    assert resp.status_code == 200
    body = resp.json()
    if not published:
        assert body == []
        return
    assert len(body) == 1
    assert body[0]["name"] == DEPLOYED_NAME
    assert body[0]["expression"] == (DEPLOYED_EXPR if role == "modeler" else None)
    if role == "viewer":
        assert body[0]["business_definition"] is None
    # Governance stays live, so a deprecation still takes effect without deploy.
    assert body[0]["certification_status"] == "certified"


@pytest.mark.asyncio
async def test_builder_without_the_flag_still_sees_the_draft(client, preview_author, kpi_effective_role):  # noqa: F811
    live = _live_kpi()
    live.is_deployed = False
    db = _db(
        model=_deployed_model(),
        version=_version([_snapshot_kpi()]),
        live_kpis=[live],
    )
    resp = await _list(client, db, query="")

    assert resp.status_code == 200
    assert resp.json()[0]["name"] == DRAFT_NAME
    assert resp.json()[0]["expression"] == DRAFT_EXPR


@pytest.mark.asyncio
async def test_invalid_snapshot_fails_closed_even_with_no_live_kpis(client):  # noqa: F811
    """Bug-8726: an empty catalogue still refuses an invalid deployed snapshot.

    Matches ``list_named_sets``, which already failed closed here.
    """
    broken_version = types.SimpleNamespace(
        id=VERSION_ID,
        model_id=TEST_MODEL_ID,
        snapshot_json={"schema_version": 1},
    )
    db = _db(model=_deployed_model(), version=broken_version, live_kpis=[])
    resp = await _list(client, db, query="?deployed_only=true")

    assert resp.status_code == 409
    assert "DEPLOYED_SNAPSHOT_INVALID" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize(("field", "explicit_null"), [("name", False), ("direction", True)])
async def test_invalid_kpi_definition_fails_closed_with_live_kpis(client, detail, field, explicit_null):  # noqa: F811
    snapshot_kpi = _snapshot_kpi()
    if explicit_null:
        snapshot_kpi[field] = None
    else:
        del snapshot_kpi[field]
    db = _db(
        model=_deployed_model(), version=_version([snapshot_kpi]), live_kpis=[_live_kpi()],
    )
    with patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)):
        resp = await _list(client, db, query=f"/{KPI_ID}" if detail else "?deployed_only=true")

    assert resp.status_code == 409
    assert f"DEPLOYED_SNAPSHOT_INVALID: kpis.{field}" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_kpi_created_since_last_deploy_is_withheld(client):  # noqa: F811
    other = _snapshot_kpi()
    other["id"] = str(uuid.uuid4())
    db = _db(
        model=_deployed_model(), version=_version([other]), live_kpis=[_live_kpi()],
    )
    resp = await _list(client, db, query="?deployed_only=true")

    assert resp.status_code == 200
    assert resp.json() == []
