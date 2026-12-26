"""G21-REV-02: scoped aggregate suggestions must never be broadened silently."""
import json
import types
from unittest.mock import patch

import pytest
from src.tools.spec import SuggestAggregateToolCall, ToolCallParseError, parse_tool_call


def _request(body, *, missing_wrapper=False):
    raw = json.dumps({"suggest_aggregate": body}, separators=(",", ":"))
    return raw[:-1] if missing_wrapper else raw


class _OptimizerClient:
    def __init__(self):
        self.posts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, url, **kwargs):
        self.posts.append((url, kwargs))

        class Response:
            status_code = 200

            @staticmethod
            def json():
                return {"status": "recorded", "weight": 1}

        return Response()


@pytest.mark.parametrize("scope_field,scope_value", [
    ("where", [{"name": "year", "op": "eq", "value": 2025}]),
    ("having", [{"name": "revenue", "op": "gt", "value": 10}]),
    ("limit", 10),
])
@pytest.mark.parametrize("missing_wrapper", [False, True])
@pytest.mark.asyncio
async def test_scoped_aggregate_is_rejected_before_optimizer_post(
    scope_field, scope_value, missing_wrapper,
):
    from src.pipeline import _run_suggest_aggregate_branch

    body = {
        "model_id": "model-1", "measures": ["revenue"],
        "dimensions": ["country"], scope_field: scope_value,
    }
    client = _OptimizerClient()
    with (
        patch("src.pipeline.httpx.AsyncClient", return_value=client),
        pytest.raises(ToolCallParseError, match=scope_field),
    ):
        call = parse_tool_call(_request(body, missing_wrapper=missing_wrapper))
        assert isinstance(call, SuggestAggregateToolCall)
        await _run_suggest_aggregate_branch(
            None, call, "test-token", None, {"input": 0, "output": 0},
        )
    assert client.posts == []


@pytest.mark.asyncio
async def test_supported_aggregate_still_reaches_optimizer():
    from src.pipeline import _run_suggest_aggregate_branch

    client = _OptimizerClient()
    body = {
        "model_id": "model-1", "measures": ["revenue"],
        "dimensions": ["country"], "description": "Improve performance",
    }
    with (
        patch("src.pipeline.httpx.AsyncClient", return_value=client),
        patch("src.pipeline.apply_output_guardrails",
              lambda cfg, text: types.SimpleNamespace(text=text, actions=[])),
        patch("src.pipeline._narration_publisher", lambda cfg, pub: None),
    ):
        call = parse_tool_call(_request(body))
        assert isinstance(call, SuggestAggregateToolCall)
        outcome = await _run_suggest_aggregate_branch(
            None, call, "test-token", None, {"input": 0, "output": 0},
        )
    assert outcome.status == "ok"
    assert len(client.posts) == 1
    assert client.posts[0][1]["json"] == {
        "model_id": "model-1", "requested_grain": ["country"],
        "requested_measures": ["revenue"],
    }
