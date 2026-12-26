"""Projection metadata follows the router's bind and preserves request scope."""
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from shared.semantic.named_set_deadline import NAMED_SET_DEADLINE_HEADER
from src import router_client as client


@pytest.mark.asyncio
@pytest.mark.parametrize("verdicts,include_field", [
    ([True], True), ([False], False), ([False], True), ([], False), ([1], False),
])
async def test_join_key_metadata_requires_a_successful_bind(monkeypatch, verdicts, include_field):
    field = {"kind": "dimension", "name": "OrderDate", "data_type": "date"}
    body = {"verdicts": verdicts, "join_key_fields": [field if include_field else None]}
    post = AsyncMock(return_value=httpx.Response(
        200, json=body, request=httpx.Request("POST", "http://owner/explain/batch"),
    ))
    started = time.time()
    transport = AsyncMock()
    transport.__aenter__.return_value.post = post
    monkeypatch.setattr(client.httpx, "AsyncClient", lambda **kwargs: transport)
    token = client.xmla_query_scope.set({"model_id": "model", "fact_group_id": "group",
        "model_personas": {"other": "other-persona"}, "deployed_versions": {"model": "version"}})
    try:
        if not verdicts or type(verdicts[0]) is not bool or (include_field and not verdicts[0]):
            with pytest.raises(ValueError, match="query-router"):
                await client.bound_join_key_fields("model", ['SELECT "OrderDate" FROM "sales"'],
                    "caller-token", persona_id="persona", deployed_version_id="version")
        else:
            assert await client.bound_join_key_fields("model", ['SELECT "OrderDate" FROM "sales"'],
                "caller-token", persona_id="persona", deployed_version_id="version") == ([field] if include_field else [])
        body = post.await_args.kwargs["json"]
        assert body == {"model_id": "model", "statements": ['SELECT "OrderDate" FROM "sales"'],
            "persona_id": "persona", "require_verdicts": True, "fact_group_id": "group",
            "model_personas": {"other": "other-persona"}, "expected_deployed_version_id": "version",
            "include_join_key_fields": True}
        headers = dict(post.await_args.kwargs["headers"])
        # The router receives the caller's remaining time for named-set reads.
        assert float(headers.pop(NAMED_SET_DEADLINE_HEADER)) > started
        assert headers == {"Authorization": "Bearer caller-token"}
        assert post.await_args.args[0].endswith("/api/v1/explain/batch")
    finally:
        client.xmla_query_scope.reset(token)
