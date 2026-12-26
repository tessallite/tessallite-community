"""Bug-9881: KPI evaluation is a CONSUMPTION route, pinned to the deployed model.

``/kpis/{id}/evaluate`` and ``/kpis/evaluate-batch`` are the routes that produce
the number an Excel cell, a scorecard card, an XMLA KPI member and the agent's
answer all show.  Every other BI-facing read already pins to the deployed
snapshot (F-013-01, F-017-05, Bug-8384); these two did not accept
``deployed_only`` at all, so a caller could not ask for the served definition
and an UNDEPLOYED model silently answered from the live editor draft.

The routes now default ``deployed_only`` to TRUE — a served number is always
the deployed one — and the SPA's KPI authoring panel is the single caller that
opts out to preview the draft it is editing.

Test escape: the existing deploy-authority coverage (Bug-8710) asserted the
LIST route only, and every evaluate test used an undeployed mock model, so the
live-draft fallback was the tested path rather than the guarded one.
"""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from shared.db.models import KPI, Measure
from src.kpi_cache import get_kpi_cache

from .conftest import (
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,  # noqa: F401 -- pytest fixture
    make_mock_db,
    make_model,
    routed_execute,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("kpi_effective_role")]

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/kpis"

KPI_ID = uuid.uuid4()
VERSION_ID = uuid.uuid4()
MEASURE_ID = uuid.uuid4()

EXPRESSION = 'measure("Revenue")'
DEPLOYED_TARGET = 2000.0
DRAFT_TARGET = 500.0
ROUTER_VALUE = 900.0


def _live_kpi(target_value: float = DRAFT_TARGET) -> KPI:
    """The LIVE row: a modeller has edited the target but not deployed."""
    return KPI(
        id=KPI_ID,
        model_id=TEST_MODEL_ID,
        name="Revenue KPI",
        kpi_type="simple_measure",
        expression=EXPRESSION,
        direction="higher_is_better",
        target_type="static",
        target_value=target_value,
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
        status_graphic="Traffic Light",
        trend_graphic="Standard Arrow",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def _snapshot_kpi(target_value: float = DEPLOYED_TARGET) -> dict:
    return {
        "id": str(KPI_ID),
        "model_id": str(TEST_MODEL_ID),
        "name": "Revenue KPI",
        "kpi_type": "simple_measure",
        "expression": EXPRESSION,
        "direction": "higher_is_better",
        "target_type": "static",
        "target_value": target_value,
        "calc_agg_mode": "automatic",
        "trend_period": "month",
        "trend_threshold": 0.01,
        "trend_sparkline_periods": 12,
        "null_display_value": "N/A",
        "status_graphic": "Traffic Light",
        "trend_graphic": "Standard Arrow",
    }


def _model(*, deployed: bool):
    model = make_model()
    model.deployed_version_id = VERSION_ID if deployed else None
    model.deploy_epoch = 2 if deployed else 0
    model.data_epoch = 0
    model.fiscal_year_start_month = None
    return model


def _version(kpi_rows: list[dict]):
    return types.SimpleNamespace(
        id=VERSION_ID,
        model_id=TEST_MODEL_ID,
        snapshot_json={
            "schema_version": 1,
            "measures": [{"id": str(MEASURE_ID), "model_id": str(TEST_MODEL_ID),
                          "name": "Revenue", "default_agg": "sum"}],
            "kpis": kpi_rows,
        },
    )


def _db(*, model, version, live_kpi, additional_kpis=()):
    db = make_mock_db()

    async def _get(cls, obj_id):
        if obj_id == KPI_ID:
            return live_kpi
        if obj_id == TEST_MODEL_ID:
            return model
        if obj_id == VERSION_ID:
            return version
        return None

    db.get = AsyncMock(side_effect=_get)
    db.execute = AsyncMock(
        side_effect=routed_execute(
            kpis=[live_kpi, *additional_kpis] if live_kpi else [],
            measures=[Measure(id=MEASURE_ID, model_id=TEST_MODEL_ID, name="Revenue",
                              default_agg="sum", measure_type="standard")],
        )
    )
    return db


async def _router_value(model_id, query, bearer, timeout_s=30.0, **kwargs):
    return {"rows": [{"value": ROUTER_VALUE}], "cells": [{"value": ROUTER_VALUE}]}


async def _router_probe(*, statements, **kwargs):
    return [True] * len(statements)


async def _evaluate(client, db, *, query: str = "", clear_cache: bool = True):  # noqa: F811
    # The evaluation cache is process-wide and keyed on (kpi, definition
    # version); these cases deliberately reuse one KPI id under different
    # definitions, so each must start from a cold cache.
    if clear_cache:
        get_kpi_cache().clear()
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch(
            "src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)
        ),
        patch("src.api.kpis._execute_via_router", side_effect=_router_value),
        patch("src.api.kpis.probe_binds_batch", side_effect=_router_probe),
    ):
        return await client.post(f"{PREFIX}/{KPI_ID}/evaluate{query}")


async def _evaluate_batch(client, db, *, query: str = "", clear_cache: bool = True):  # noqa: F811
    if clear_cache:
        get_kpi_cache().clear()
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch(
            "src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=None)
        ),
        patch("src.api.kpis._execute_via_router", side_effect=_router_value),
        patch("src.api.kpis.probe_binds_batch", side_effect=_router_probe),
        patch("src.api.kpis._upsert_kpi_latest_batch", new_callable=AsyncMock),
    ):
        return await client.post(
            f"{PREFIX}/evaluate-batch{query}", json={"kpi_ids": [str(KPI_ID)]}
        )


# ---------------------------------------------------------------------------
# The defect: an undeployed draft edit changed the served number.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_draft_target_edit_does_not_change_the_served_number(client):  # noqa: F811
    """The modeller has changed the target to 500 and NOT deployed.

    A consumption evaluation must still answer against the deployed 1000.
    """
    db = _db(
        model=_model(deployed=True),
        version=_version([_snapshot_kpi(DEPLOYED_TARGET)]),
        live_kpi=_live_kpi(DRAFT_TARGET),
    )
    resp = await _evaluate(client, db)

    assert resp.status_code == 200
    body = resp.json()
    assert body["value"] == ROUTER_VALUE
    assert body["target"] == DEPLOYED_TARGET
    # 900 against a target of 1000 is BEHIND; against the draft 500 it would be
    # ahead, so the status flips with the definition — this is the wrong number.
    assert body["status"] == -1


@pytest.mark.asyncio
async def test_the_same_edit_lands_once_it_is_deployed(client):  # noqa: F811
    """Deploy publishes the edit into the snapshot; only then does it serve."""
    db = _db(
        model=_model(deployed=True),
        version=_version([_snapshot_kpi(DRAFT_TARGET)]),
        live_kpi=_live_kpi(DRAFT_TARGET),
    )
    resp = await _evaluate(client, db)

    assert resp.status_code == 200
    body = resp.json()
    assert body["target"] == DRAFT_TARGET
    assert body["status"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_builder_evaluates_the_edited_definition_of_a_deployed_kpi(client, preview_author, batch):  # noqa: F811
    """Bug-13728: the Model Builder's Evaluate shows the number of the
    definition being edited, also for a KPI that is in the deployment.

    The opt-out is builder-only; a consumption call made afterwards is still
    served the deployed definition, never a value cached from the preview.
    """
    db = _db(
        model=_model(deployed=True),
        version=_version([_snapshot_kpi(DEPLOYED_TARGET)]),
        live_kpi=_live_kpi(DRAFT_TARGET),
    )
    evaluate = _evaluate_batch if batch else _evaluate

    def target(response):
        assert response.status_code == 200, response.text
        body = response.json()
        return body["results"][0]["target"] if batch else body["target"]

    assert target(await evaluate(client, db, query="?deployed_only=false")) == DRAFT_TARGET
    assert target(await evaluate(client, db, clear_cache=False)) == DEPLOYED_TARGET


# ---------------------------------------------------------------------------
# An UNDEPLOYED model has no serving authority at all.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_undeployed_model_is_withheld_from_a_consumption_call(client):  # noqa: F811
    db = _db(model=_model(deployed=False), version=None, live_kpi=_live_kpi())
    resp = await _evaluate(client, db)

    assert resp.status_code == 404
    assert "deployed" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_undeployed_model_still_previews_for_the_builder(client, preview_author):  # noqa: F811
    db = _db(model=_model(deployed=False), version=None, live_kpi=_live_kpi())
    resp = await _evaluate(client, db, query="?deployed_only=false")

    assert resp.status_code == 200
    assert resp.json()["target"] == DRAFT_TARGET


@pytest.mark.asyncio
async def test_kpi_absent_from_the_deployed_version_is_withheld(client):  # noqa: F811
    other = _snapshot_kpi()
    other["id"] = str(uuid.uuid4())
    db = _db(
        model=_model(deployed=True),
        version=_version([other]),
        live_kpi=_live_kpi(),
    )
    resp = await _evaluate(client, db)

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_invalid_deployed_snapshot_fails_closed(client):  # noqa: F811
    broken = types.SimpleNamespace(
        id=VERSION_ID, model_id=TEST_MODEL_ID, snapshot_json={"schema_version": 1},
    )
    db = _db(model=_model(deployed=True), version=broken, live_kpi=_live_kpi())
    resp = await _evaluate(client, db)

    assert resp.status_code == 409
    assert "DEPLOYED_SNAPSHOT_INVALID" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# The batch route carries the same contract.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_withholds_an_undeployed_model(client):  # noqa: F811
    db = _db(model=_model(deployed=False), version=None, live_kpi=_live_kpi())
    resp = await _evaluate_batch(client, db)

    assert resp.status_code == 200
    results = resp.json()["results"]
    # Withheld, exactly as a KPI missing from a deployed snapshot is: no value
    # is served from the live editor draft.
    assert all(r["value"] is None for r in results)


@pytest.mark.asyncio
async def test_batch_builder_opt_out_evaluates_the_draft(client, preview_author):  # noqa: F811
    db = _db(model=_model(deployed=False), version=None, live_kpi=_live_kpi())
    resp = await _evaluate_batch(client, db, query="?deployed_only=false")

    assert resp.status_code == 200
    results = resp.json()["results"]
    assert [r["value"] for r in results] == [ROUTER_VALUE]
    assert results[0]["target"] == DRAFT_TARGET


@pytest.mark.asyncio
@pytest.mark.parametrize("has_persona", [False, True])
@pytest.mark.parametrize("admitted", [False, True])
async def test_new_draft_on_deployed_model_uses_live_persona_proof(client, has_persona, admitted):
    """A draft requires a successful bind with or without a persona (Bug-12427, Bug-18065)."""
    from src.auth.middleware import CurrentUser, get_current_user
    from src.main import app

    live = _live_kpi()
    live.is_deployed = False
    model = _model(deployed=True)
    version = _version([])
    db = _db(model=model, version=version, live_kpi=live)
    persona = types.SimpleNamespace(id=uuid.uuid4()) if has_persona else None
    get_kpi_cache().clear()
    proof = AsyncMock(side_effect=lambda **kwargs: [admitted] * len(kwargs["statements"]))
    router = AsyncMock(spec=httpx.AsyncClient)
    router.__aenter__.return_value = router
    router.post.return_value = httpx.Response(200, json={"rows": [{"value": ROUTER_VALUE}]})
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user_id="builder@example.test", tenant_id="acme", email="builder@example.test",
        role="modeler", raw_token="builder-token",
    )
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.resolve_effective_persona", AsyncMock(return_value=persona)),
        patch("src.api.kpis._kpi_policy_fingerprint", AsyncMock(return_value="draft-policy")),
        patch("src.api.kpis.probe_binds_batch", proof),
        patch("httpx.AsyncClient", return_value=router),
    ):
        response = await client.post(f"{PREFIX}/{KPI_ID}/evaluate?deployed_only=false")
    assert response.status_code == (200 if admitted else 404), response.text
    proof.assert_awaited_once()
    assert proof.await_args.kwargs["persona_id"] == (str(persona.id) if persona else None)
    if admitted:
        assert response.json()["value"] == ROUTER_VALUE
        assert response.json()["target"] == DRAFT_TARGET
    else:
        router.post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "value", "target", "nested", "draft_only", "scoped_draft", "unpublished", "denied_edit",
])
async def test_adhoc_reference_definition_follows_authority(client, override_auth, case):
    from sqlglot import exp, parse_one

    live = _live_kpi()
    live.expression = 'measure("Draft only")' if case == "denied_edit" else f"{EXPRESSION} * 2"
    draft_only = case in {"draft_only", "scoped_draft"}
    live.is_deployed = not draft_only and case != "unpublished"
    snapshot = [] if draft_only else [_snapshot_kpi()]
    additional = []
    reference = f'kpi("{live.name}")'
    if case == "nested":
        parent = _live_kpi()
        parent.id, parent.name, parent.expression = uuid.uuid4(), "Parent", reference
        additional.append(parent)
        snapshot.append(dict(_snapshot_kpi(), id=str(parent.id), name=parent.name, expression=reference))
        reference = f'kpi("{parent.name}")'
    db = _db(
        model=_model(deployed=True), version=_version(snapshot),
        live_kpi=live, additional_kpis=additional,
    )
    payload = {"expression": reference}
    if case == "target":
        payload = {"expression": EXPRESSION, "target_expression": reference}
    scoped = case in {"scoped_draft", "unpublished"}
    persona = types.SimpleNamespace(id=uuid.uuid4()) if scoped else None
    denied = uuid.uuid4()

    async def bind(*, statements, persona_id, **kwargs):
        return [
            persona_id != str(denied) and "Draft only" not in sql
            for sql in statements
        ]

    async def execute(url, *, json, **kwargs):
        query = parse_one(json["raw_query"])
        product = query.find(exp.Mul)
        value = 100 * int(product.expression.this) if product is not None else 100
        return httpx.Response(200, json={"rows": [{"value": value}]})

    router = AsyncMock(spec=httpx.AsyncClient)
    router.__aenter__.return_value = router
    router.post.side_effect = execute
    get_kpi_cache().clear()
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.resolve_effective_persona", AsyncMock(return_value=persona)),
        patch("src.api.kpis._kpi_policy_fingerprint", AsyncMock(return_value="preview-policy")),
        patch("src.api.kpis.probe_binds_batch", side_effect=bind),
        patch("src.api.kpis.consume_action_quota", return_value=True),
        patch("httpx.AsyncClient", return_value=router),
    ):
        override_auth.role = "modeler"
        if case == "scoped_draft":
            admitted = persona.id
            persona.id = denied
            refused = await client.post(f"{PREFIX}/evaluate-adhoc", json=payload)
            assert refused.status_code == 403, refused.text
            router.post.assert_not_awaited()
            persona.id = admitted
        preview = await client.post(f"{PREFIX}/evaluate-adhoc", json=payload)
        assert preview.status_code == 200, preview.text
        field = "target" if case == "target" else "value"
        if case == "denied_edit":
            assert preview.json()["evaluation_failed"] and preview.json()["value"] is None
            router.post.assert_not_awaited()
        else:
            assert preview.json()[field] == 200
        if case == "value":
            saved = await client.post(f"{PREFIX}/{KPI_ID}/evaluate?deployed_only=false")
            assert saved.status_code == 200, saved.text
            assert saved.json()["value"] == preview.json()["value"]

        override_auth.role = "viewer"
        served = await client.post(f"{PREFIX}/evaluate-adhoc", json=payload)
        if scoped:
            assert served.status_code == 403, served.text
        else:
            assert served.status_code == 200, served.text
            if draft_only:
                assert served.json()["evaluation_failed"] and served.json()["value"] is None
            else:
                assert served.json()[field] == 100
