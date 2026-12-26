"""Bug-10282: /execute must never send SQL that reads no model to a source.

``SELECT current_user`` names no model relation. It bound to nothing and was
dispatched verbatim to the model's source connection, returning the platform's
database user; any statement without a FROM ran outside governance.

Test escape: no test sent a FROM-less statement through the HTTP execute path;
the JDBC gateway answers such probes itself, so its suites never reached here.
Guard: a model-less statement is a 422 ``no_model_relation`` raised before
binding, so neither the binder nor the source executor is reached; a statement
that reads the model still proceeds to bind.
Tier: T3 (governed access path).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from src.api import routes as _routes

import src.api.query_parameters as qr_query_parameters
import src.api.routed_execution as qr_routed_execution

pytestmark = pytest.mark.unit


class _BindReached(Exception):
    """Raised by the patched binder: the guard let the statement through."""


async def _run(raw_query: str, **kwargs) -> tuple[AsyncMock, AsyncMock]:
    body = _routes.ExecuteRequest(
        model_id="model-1", raw_query=raw_query, protocol="jdbc", **kwargs,
    )
    bind = AsyncMock(side_effect=_BindReached())
    source = AsyncMock()
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=bind),
        patch.object(qr_routed_execution, "execute_routed_query", new=source),
    ):
        try:
            await _routes._handle_execute(
                body, db=AsyncMock(), user_identity="admin@acme-demo.com",
                tenant_id="acme-demo",
            )
        except _BindReached:
            pass
    return bind, source


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_query",
    [
        "SELECT current_user",
        "SELECT current_database()",
        "SELECT 1",
        "SELECT sum(1) GROUP BY account_type",
        "SELECT current_user UNION SELECT 'x'",
        "SELECT (SELECT current_user)",
    ],
)
async def test_modelless_statement_is_rejected_before_binding(raw_query):
    with pytest.raises(HTTPException) as exc:
        await _run(raw_query)
    assert exc.value.status_code == 422
    assert exc.value.detail["error_type"] == "no_model_relation"
    assert "FROM" in exc.value.detail["message"]


@pytest.mark.asyncio
async def test_modelless_statement_never_reaches_binder_or_source():
    bind = AsyncMock()
    source = AsyncMock()
    body = _routes.ExecuteRequest(
        model_id="model-1", raw_query="SELECT current_user", protocol="jdbc",
    )
    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=bind),
        patch.object(qr_routed_execution, "execute_routed_query", new=source),
        pytest.raises(HTTPException),
    ):
        await _routes._handle_execute(
            body, db=AsyncMock(), user_identity="admin@acme-demo.com",
            tenant_id="acme-demo",
        )
    bind.assert_not_awaited()
    source.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_query",
    [
        'SELECT SUM("Revenue") FROM "modely"',
        "SELECT channel_code FROM modely GROUP BY channel_code",
        "WITH x AS (SELECT channel_code FROM modely) SELECT * FROM x",
        "SELECT COUNT(*) FROM (SELECT channel_code FROM modely) t",
    ],
)
async def test_statement_reading_the_model_still_binds(raw_query):
    bind, source = await _run(raw_query)
    bind.assert_awaited_once()
    source.assert_not_awaited()
