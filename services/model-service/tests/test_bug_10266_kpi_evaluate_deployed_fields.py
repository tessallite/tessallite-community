"""Bug-10266: deployed KPI evaluation resolves the fields it names from the deployed snapshot.

``/kpis/{id}/evaluate`` and ``/kpis/evaluate-batch`` serve the deployed KPI
definition. The measures, dimensions and time column that definition names
were still read from the live draft, so renaming or deleting a referenced
measure in the draft refused a restricted persona (403 / withheld) or broke
the value, although the deployed model still defines the field.

Test escape: Bug-9881 covered the served DEFINITION with an unrestricted
persona and an unchanged draft, so the draft lookups were never divergent.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from shared.db.models import Dimension, Measure
from src.api.kpis import _resolve_time_column
from src.kpi_cache import get_kpi_cache
from src.kpi_deploy_resolver import ServedSemanticRows

from .conftest import (
    TEST_MODEL_ID,
    async_gen_from,
    client,  # noqa: F401 -- pytest fixture
    make_mock_db,
    routed_execute,
)
from .test_bug_9881_kpi_evaluate_deploy_authority import (
    KPI_ID,
    PREFIX,
    ROUTER_VALUE,
    VERSION_ID,
    _live_kpi,
    _model,
    _snapshot_kpi,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("kpi_effective_role")]

REVENUE_ID = uuid.uuid4()
ORDER_DATE_ID = uuid.uuid4()
OTHER_ID = uuid.uuid4()


def _db(*, live_measures, live_dimensions):
    model = _model(deployed=True)
    version = types.SimpleNamespace(
        id=VERSION_ID,
        model_id=TEST_MODEL_ID,
        snapshot_json={
            "schema_version": 1,
            "measures": [{"id": str(REVENUE_ID), "name": "Revenue", "default_agg": "sum"}],
            "dimensions": [{"id": str(ORDER_DATE_ID), "name": "order_date", "is_time_dim": True}],
            "kpis": [_snapshot_kpi()],
        },
    )
    live_kpi = _live_kpi()

    async def _get(cls, obj_id):
        return {KPI_ID: live_kpi, TEST_MODEL_ID: model, VERSION_ID: version}.get(obj_id)

    db = make_mock_db()
    db.get = AsyncMock(side_effect=_get)
    db.execute = AsyncMock(side_effect=routed_execute(
        kpis=[live_kpi], measures=live_measures, dimensions=live_dimensions,
    ))
    return db


def _renamed_draft():
    return dict(
        live_measures=[Measure(id=REVENUE_ID, model_id=TEST_MODEL_ID, name="Revenue_draft")],
        live_dimensions=[Dimension(id=ORDER_DATE_ID, model_id=TEST_MODEL_ID, name="order_date_draft")],
    )


def _persona(measures=(REVENUE_ID,)):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        included_measure_ids=[str(m) for m in measures],
        included_dimension_ids=[str(ORDER_DATE_ID)],
    )


async def _post(client, db, persona, path, **kwargs):  # noqa: F811
    """The owner's 14.4b bind verdict is supplied at this deployed-field test boundary."""
    get_kpi_cache().clear()
    sent: list[str] = []

    async def _router(model_id, query, bearer, timeout_s=30.0, **kw):
        sent.append(str(query))
        return {"rows": [{"value": ROUTER_VALUE}], "cells": [{"value": ROUTER_VALUE}]}

    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=persona)),
        patch("src.api.kpis._kpi_binds_for_persona", new=AsyncMock(
            return_value=str(REVENUE_ID) in persona.included_measure_ids,
        )),
        patch("src.api.kpis._execute_via_router", side_effect=_router),
        patch("src.api.kpis._upsert_kpi_latest_batch", new_callable=AsyncMock),
    ):
        resp = await client.post(f"{PREFIX}{path}", **kwargs)
    return resp, sent


@pytest.mark.asyncio
async def test_evaluate_survives_a_draft_measure_rename(client):  # noqa: F811
    resp, sent = await _post(client, _db(**_renamed_draft()), _persona(), f"/{KPI_ID}/evaluate")

    assert resp.status_code == 200
    assert resp.json()["value"] == ROUTER_VALUE
    assert sent and all("Revenue_draft" not in q for q in sent)


@pytest.mark.asyncio
async def test_evaluate_survives_a_draft_measure_delete(client):  # noqa: F811
    db = _db(live_measures=[], live_dimensions=[])
    resp, _ = await _post(client, db, _persona(), f"/{KPI_ID}/evaluate")

    assert resp.status_code == 200
    assert resp.json()["value"] == ROUTER_VALUE


@pytest.mark.asyncio
async def test_evaluate_still_refuses_a_denied_measure(client):  # noqa: F811
    """Owner's 14.4b decision returns an opaque 404 for a denied KPI."""
    resp, sent = await _post(client, _db(**_renamed_draft()), _persona((OTHER_ID,)), f"/{KPI_ID}/evaluate")

    assert resp.status_code == 404
    assert sent == []


@pytest.mark.asyncio
async def test_batch_evaluate_survives_a_draft_measure_rename(client):  # noqa: F811
    resp, _ = await _post(
        client, _db(**_renamed_draft()), _persona(), "/evaluate-batch",
        json={"kpi_ids": [str(KPI_ID)]},
    )

    assert resp.status_code == 200
    results = resp.json()["results"]
    assert [r["kpi_id"] for r in results] == [str(KPI_ID)]
    assert results[0]["value"] == ROUTER_VALUE


@pytest.mark.asyncio
async def test_time_column_comes_from_the_deployed_dimension_not_the_draft():
    draft = Dimension(id=ORDER_DATE_ID, model_id=TEST_MODEL_ID, name="order_date_draft", is_time_dim=True)
    db = make_mock_db()
    db.get = AsyncMock(return_value=draft)

    def served(*dims):
        return ServedSemanticRows(measures=[], dimensions=list(dims))

    deployed = Dimension(id=ORDER_DATE_ID, name="order_date", is_time_dim=True)
    assert await _resolve_time_column(db, ORDER_DATE_ID, TEST_MODEL_ID, served(deployed)) == "order_date"
    assert await _resolve_time_column(db, ORDER_DATE_ID, TEST_MODEL_ID, served()) is None
    db.get.assert_not_awaited()
    # A draft (builder) evaluation keeps reading the live dimension.
    assert await _resolve_time_column(db, ORDER_DATE_ID, TEST_MODEL_ID) == "order_date_draft"
