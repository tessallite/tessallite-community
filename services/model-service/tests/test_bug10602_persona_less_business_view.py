"""Published field lists obey the router verdict for business and Technical views."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, async_gen_from, bound_catalogue, make_mock_db

pytestmark = [pytest.mark.unit, pytest.mark.real_field_surface]


@pytest.mark.parametrize("family", ["measures", "dimensions"])
@pytest.mark.parametrize("include_hidden,technical", [(False, False), (True, False), (True, True)])
async def test_published_fields_follow_the_persona_even_with_include_hidden(
    client, family, include_hidden, technical,
):
    visible, hidden = uuid4(), uuid4()
    persona_id = uuid4() if technical else None
    fields = [
        {
            "id": str(field_id), "model_id": str(TEST_MODEL_ID), "name": name,
            "display_name": name, "source_column_id": None, "measure_type": "standard",
            "data_type": "numeric", "default_agg": "sum", "is_additive": True,
            "expression": None, "is_time_dim": False, "time_grain": None,
        }
        for field_id, name in ((visible, "revenue"), (hidden, "cost_key"))
    ]
    with (
        patch(f"src.api.{family}.get_tenant_db", async_gen_from(make_mock_db())),
        patch(f"src.api.{family}.ensure_model_in_project", new=AsyncMock()),
        bound_catalogue(family, fields, [visible, hidden] if technical else [visible], persona_id=persona_id) as router,
    ):
        params = {"deployed_only": "true", "include_hidden": str(include_hidden).lower()}
        if persona_id:
            params["persona_id"] = str(persona_id)
        response = await client.get(
            f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/{family}", params=params,
        )
    assert response.status_code == 200, response.text
    assert [row["name"] for row in response.json()] == (["cost_key", "revenue"] if technical else ["revenue"])
    assert router.await_args.kwargs["persona_id"] == (str(persona_id) if persona_id else None)
