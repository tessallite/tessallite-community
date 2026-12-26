"""
Tests for POST /api/v1/projects/{project_id}/models/{model_id}/validate.

The route returns the faults of the one validity pass (``model_verdicts``),
so every kind of model fault Model Health records is a violation here too.

Run from tessallite/services/model-service/:
    pytest tests/test_validation_endpoint.py
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.db.models import Dimension, Measure, Model
from shared.semantic.model_validator import ModelVerdicts, SharedCalculationFault

from .conftest import (
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    make_mock_db,
)

_VALID_URL = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/validate"


def _db():
    db = make_mock_db()

    async def _get(entity, entity_id):
        if entity is Model:
            return types.SimpleNamespace(
                id=entity_id, project_id=TEST_PROJECT_ID, display_name="Sales model",
            )
        return None

    db.get = AsyncMock(side_effect=_get)
    return db


def _verdicts(*, dimensions=(), measures=(), fact_group_error=None, shared=()):
    return ModelVerdicts(
        structure=MagicMock(),
        dimensions=list(dimensions),
        measures=list(measures),
        fact_group_error=fact_group_error,
        shared_calculations=list(shared),
    )


async def _validate(client, verdicts):
    with (
        patch("src.api.validation.get_tenant_db", async_gen_from(_db())),
        patch("src.api.validation.model_verdicts", AsyncMock(return_value=verdicts)),
        patch("src.api.validation.measure_role_warnings", AsyncMock(return_value=[])),
    ):
        return await client.post(_VALID_URL)


@pytest.mark.asyncio
async def test_valid_model_returns_no_violations(client):
    resp = await _validate(client, _verdicts(
        dimensions=[(Dimension(id=uuid.uuid4(), name="country"), None)],
        measures=[(Measure(id=uuid.uuid4(), name="revenue"), None)],
    ))

    assert resp.status_code == 200
    assert resp.json() == {"valid": True, "violations": [], "measure_warnings": []}


@pytest.mark.asyncio
async def test_every_model_fault_kind_is_a_violation(client):
    """The read-only route reports the fact-group fault with the field faults.

    Guards Bug-14177: a second, shorter copy of the validity pass left the
    fact-group fault out and answered "valid" for an invalid model.
    """
    recipe_id = uuid.uuid4()
    resp = await _validate(client, _verdicts(
        dimensions=[(Dimension(id=uuid.uuid4(), name="region"), "Source column no longer exists")],
        measures=[(Measure(id=uuid.uuid4(), name="profit"), "Model has no tables")],
        shared=[SharedCalculationFault(recipe_id, "Margin", "The shared calculation has no definition")],
        fact_group_error="FactGroup Sales has disconnected required occurrences.",
    ))

    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is False
    assert [(v["object_type"], v["object_name"], v["reason"]) for v in body["violations"]] == [
        ("dimension", "region", "Source column no longer exists"),
        ("measure", "profit", "Model has no tables"),
        ("shared_calculation", "Margin", "The shared calculation has no definition"),
        ("model", "Sales model", "FactGroup Sales has disconnected required occurrences."),
    ]
    assert body["violations"][3]["object_id"] == str(TEST_MODEL_ID)
