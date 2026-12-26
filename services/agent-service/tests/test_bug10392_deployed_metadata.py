"""Bug-10392: agent metadata describes the deployed model, not draft edits."""
from unittest.mock import patch

import httpx
from uuid import uuid4

import pytest

from src.citations.builder import build_citations
from src.derived.context import _calendar_aliases, _dimension_aliases

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_citations_omit_draft_only_fields_and_pin_published_definitions():
    model_id = uuid4()
    def owner(request):
        assert request.url.params["deployed_only"] == "true"
        if request.url.path.endswith("/dimensions"):
            return httpx.Response(403)
        return httpx.Response(200, json=[{
            "id": str(uuid4()), "name": "revenue", "effective_description": "Published revenue",
        }])

    client = httpx.AsyncClient(transport=httpx.MockTransport(owner))
    with patch("src.citations.builder.httpx.AsyncClient", return_value=client):
        citations = await build_citations(
            uuid4(), model_id, ["revenue", "draft_margin"], ["region", "draft_area"],
            [{"revenue": 42, "draft_margin": 99}], jwt_token="caller",
            scope_params=[("deployed_only", "true")],
        )
    assert [(c["kind"], c["name"], c["definition"]) for c in citations] == [
        ("measure", "revenue", "Published revenue"),
    ]
    assert citations[0]["route_type"] is None and citations[0]["filter_grain"] is None


def test_context_omits_draft_calendar_and_alias():
    snapshot = {
        "tables": [{"source_id": "published-source"}],
        "calendar_tables": [
            {"id": "published", "data_source_id": "published-source", "table_name": "fiscal"},
            {"id": "draft", "data_source_id": "draft-source", "table_name": "draft_cal"},
        ],
        "dimensions": [{"name": "region"}],
        "model_alias_map": {"alias_map": {"area": "region", "future": "draft_area"}},
    }
    assert [row["table_name"] for row in _calendar_aliases(snapshot)] == ["fiscal"]
    assert [row["alias"] for row in _dimension_aliases(snapshot)] == ["area", "region"]
