"""A refusal of the query router is shown as its sentence, never as raw JSON."""
from __future__ import annotations

import httpx

from src.api._validator_unavailable import router_refusal_text

SENTENCE = "The measures target are not available by the dimensions day in model modelz."


def test_refusal_sentence_is_read_from_both_shapes_of_the_router_answer():
    typed = httpx.Response(422, json={"detail": {
        "message": SENTENCE, "error_type": "measures_not_available_by_dimensions",
        "offending_pairs": [{"measure_name": "target", "dimension_name": "day"}]}})
    plain = httpx.Response(422, json={"detail": SENTENCE})
    assert router_refusal_text(typed) == SENTENCE
    assert router_refusal_text(plain) == SENTENCE
    assert router_refusal_text(httpx.Response(400, text="bad gateway page")) == "bad gateway page"


import pytest
from fastapi import HTTPException
from unittest.mock import AsyncMock, MagicMock


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["hierarchy_batch", "hierarchy_preview", "table_preview"])
@pytest.mark.parametrize("status_code", [422, 503])
async def test_preview_callers_keep_refusal_sentence_and_http_status(monkeypatch, caller, status_code):
    from src.api import hierarchies, table_preview
    response = httpx.Response(status_code, json={"detail": {"message": SENTENCE, "error_type": "unsupported_grain"}})
    client = AsyncMock()
    client.post.return_value = response
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=client)
    manager.__aexit__ = AsyncMock(return_value=False)
    module = table_preview if caller == "table_preview" else hierarchies
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: manager)
    with pytest.raises(HTTPException) as error:
        if caller == "hierarchy_batch":
            await hierarchies._introspect_batch_via_router("model", [("key", "SELECT 1")], "bearer")
        elif caller == "hierarchy_preview":
            await hierarchies._execute_via_router("model", "SELECT 1", "bearer")
        else:
            await table_preview._introspect_via_router("model", "SELECT 1", "bearer")
    assert error.value.status_code == status_code
    assert error.value.detail == SENTENCE
