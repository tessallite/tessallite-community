from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from fastapi import HTTPException

from src.api import routes

import src.api.query_execution as qr_query_execution


@pytest.mark.asyncio
async def test_execution_context_discovery_uses_single_physical_result_column(monkeypatch):
    model_id = str(uuid.uuid4())
    model = SimpleNamespace(slug="facts")
    db = AsyncMock()
    db.get = AsyncMock(return_value=model)
    user = routes.CurrentUser("u", "tenant", "u@example.test", role="viewer")
    body = routes.DiscoverMembersRequest(
        model_id=model_id, dimension_name="RegionAlias", execution_context=True, limit=5,
    )
    monkeypatch.setattr('src.api.discover_members._discover_dimension_is_jsonb', AsyncMock(return_value=False))
    execute = AsyncMock(return_value=SimpleNamespace(
        rows=[{"physical_region": "Éclair"}], truncated=False,
        executed_deployed_version_id="v1", executed_deploy_epoch=3,
        security_rules_applied=["policy"],
    ))
    monkeypatch.setattr(qr_query_execution, "_handle_execute", execute)
    result = await routes._handle_discover_members(body, db, current_user=user)
    assert [member["value"] for member in result.members] == ["Éclair"]
    call = execute.await_args.args[0]
    assert "LIMIT 6" in call.raw_query


@pytest.mark.asyncio
async def test_execution_context_discovery_rejects_ambiguous_result_columns(monkeypatch):
    model_id = str(uuid.uuid4())
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(slug="facts"))
    user = routes.CurrentUser("u", "tenant", "u@example.test", role="viewer")
    body = routes.DiscoverMembersRequest(
        model_id=model_id, dimension_name="RegionAlias", execution_context=True, limit=5,
    )
    monkeypatch.setattr('src.api.discover_members._discover_dimension_is_jsonb', AsyncMock(return_value=False))
    monkeypatch.setattr(qr_query_execution, "_handle_execute", AsyncMock(return_value=SimpleNamespace(
        rows=[{"physical_region": "A", "display_region": "A"}], truncated=False,
        executed_deployed_version_id="v1", executed_deploy_epoch=3,
        security_rules_applied=[],
    )))
    with pytest.raises(HTTPException) as exc:
        await routes._handle_discover_members(body, db, current_user=user)
    assert exc.value.status_code == 422
