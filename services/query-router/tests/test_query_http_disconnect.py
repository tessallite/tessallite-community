"""Exercise the normal HTTP execution entry with an ASGI disconnect."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from shared.auth.middleware import CurrentUser, get_current_user
from src.api import routes
from src.main import app


@pytest.fixture
def authenticated_query(monkeypatch):
    model = SimpleNamespace(id=uuid4(), project_id=uuid4())
    user = CurrentUser("analyst@example.com", "tenant", "analyst@example.com")

    async def caller():
        return user

    async def tenant_db(_tenant_id):
        yield SimpleNamespace()

    monkeypatch.setitem(app.dependency_overrides, get_current_user, caller)
    monkeypatch.setattr("shared.db.session.get_tenant_db", tenant_db)
    monkeypatch.setattr("shared.auth.project_access.load_authorized_model", AsyncMock(return_value=model))
    monkeypatch.setattr("src.security.persona_gate.resolve_execution_persona", AsyncMock(return_value=None))
    return {"model_id": str(model.id), "raw_query": "SELECT 1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [False, True], ids=["completed", "refused"])
async def test_http_query_finishes_named_list_dependency_cleanup(monkeypatch, authenticated_query, refused):
    detail = {"error_type": "query_parameter_invalid", "message": "Specify a valid parameter value."}
    execute = AsyncMock(
        side_effect=HTTPException(422, detail=detail) if refused else None,
        return_value=routes.ExecuteResponse(
            rows=[{"answer": 1}], columns=["answer"], rows_returned=1,
            route_type="source", aggregate_id=None, execution_ms=1, bytes_processed=0,
        ),
    )
    monkeypatch.setattr("src.api.query_execution._handle_execute", execute)
    monkeypatch.setattr("src.api.query_failure_log._log_preexec_failure", AsyncMock())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://router",
    ) as client:
        response = await client.post("/api/v1/execute", json=authenticated_query)

    if refused:
        assert response.status_code == 422
        assert response.json()["detail"] == detail
    else:
        assert response.status_code == 200
        assert response.json()["rows"] == [{"answer": 1}]


@pytest.mark.asyncio
async def test_http_disconnect_cancels_the_running_query_and_releases_its_context(
    monkeypatch, authenticated_query,
):
    in_execution = asyncio.Event()
    disconnected = asyncio.Event()
    released = asyncio.Event()

    async def execute(*args, **kwargs):
        in_execution.set()
        try:
            await asyncio.Future()
        finally:
            released.set()

    monkeypatch.setattr("src.api.query_execution._handle_execute", execute)

    body = json.dumps(authenticated_query).encode()
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    sent = []

    async def send(message):
        sent.append(message)

    path = "/api/v1/execute"
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "root_path": "", "path": path,
        "raw_path": path.encode(), "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 1234), "server": ("testserver", 80),
    }
    request = asyncio.create_task(app(scope, receive, send))
    try:
        await asyncio.wait_for(in_execution.wait(), 3)
        disconnected.set()
        await asyncio.wait_for(asyncio.shield(request), 3)
        assert released.is_set()
        assert not any(message.get("status") == 200 for message in sent)
    finally:
        if not request.done():
            request.cancel()
        await asyncio.gather(request, return_exceptions=True)
