"""Bug-10430: metadata detail access follows the router's bound field surface."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from src.api import dimensions, measures


async def _db_stream(db):
    yield db


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module,endpoint,family,noun",
    [
        (measures, measures.get_measure, "measures", "Measure"),
        (dimensions, dimensions.get_dimension, "dimensions", "Dimension"),
    ],
)
async def test_detail_accepts_bound_published_identity_without_draft_lookup(
    module, endpoint, family, noun,
):
    from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, bound_catalogue

    field_id, persona_id, column_id = uuid4(), uuid4(), uuid4()
    row = {
        "id": str(field_id), "model_id": str(TEST_MODEL_ID), "name": "published_field",
        "data_type": "numeric", "default_agg": "sum", "is_additive": True,
        "display_name": None, "is_time_dim": False, "time_grain": None,
        "measure_type": "standard", "expression": None, "source_column_id": str(column_id),
    }
    user = SimpleNamespace(tenant_id="tenant")
    db = SimpleNamespace(get=AsyncMock(side_effect=AssertionError("draft lookup")))

    with (
        patch.object(module, "get_tenant_db", lambda _tenant: _db_stream(db)),
        patch.object(module, "ensure_model_in_project", AsyncMock()),
        patch.object(module, "enforce_model_scope"),
        bound_catalogue(
            family, [row], [field_id], persona_id=persona_id,
            other_rows={
                "columns": [{"id": str(column_id), "column_name": "amount"}],
                "model_settings": {"locale.currency": "USD"},
            },
        ),
    ):
        result = await endpoint(
            project_id=TEST_PROJECT_ID, model_id=TEST_MODEL_ID,
            **{f"{noun.lower()}_id": field_id},
            persona_id=persona_id, current_user=user, reader_role=None,
        )

    assert result.id == field_id
    assert result.name == "published_field"


def test_replaced_visibility_checks_are_absent_from_detail_routes():
    """Do not restore a second ID or lineage decision after the bound verdict."""
    import inspect

    for route in (
        measures.get_measure,
        measures._measure_catalogue,
        measures.list_available_variants,
        dimensions.get_dimension,
    ):
        source = inspect.getsource(route)
        assert "included_measure_ids" not in source
        assert "included_dimension_ids" not in source
        assert "_measure_touches_restricted_column" not in source
        assert "_dim_touches_restricted_column" not in source
