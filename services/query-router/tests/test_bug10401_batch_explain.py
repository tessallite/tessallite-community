"""Batch transport keeps the ordinary explain binder as the verdict owner."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.api import routes

import shared.auth.middleware as qr_middleware
import src.api.query_explain as qr_query_explain
import src.security.persona_gate as qr_persona_gate


@pytest.mark.asyncio
@pytest.mark.parametrize("require_verdicts", [False, True])
async def test_batch_explain_matches_single_verdicts_and_withholds_errors(monkeypatch, require_verdicts):
    statements = ["allowed", "allow_list_denied", "cls_denied"] + ([] if require_verdicts else ["router_error"])
    calls = []
    # Bug-19530: the statements share one read of the deployed field metadata.
    reads = AsyncMock(return_value=([], [], [], [], [], []))
    monkeypatch.setattr("src.api.field_compatibility._read_field_compatibility_metadata", reads)

    async def handle(body, _db, **kwargs):
        calls.append((body.raw_query, kwargs["persona_id"]))
        await routes._load_field_compatibility_metadata("model", "v1", _db)
        if body.raw_query == "allow_list_denied":
            raise HTTPException(status_code=403, detail="persona allow-list")
        if body.raw_query == "cls_denied":
            raise HTTPException(status_code=422, detail="column restricted")
        if body.raw_query == "router_error":
            raise RuntimeError("unavailable")
        return object()

    async def tenant_db(_tenant):
        yield object()

    monkeypatch.setattr(qr_query_explain, "_handle_explain", handle)
    monkeypatch.setattr('shared.db.session.get_tenant_db', tenant_db)
    monkeypatch.setattr('shared.auth.project_access.load_authorized_model', AsyncMock())
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(
        return_value=SimpleNamespace(id="persona"),
    ))
    monkeypatch.setattr(qr_middleware, "enforce_model_scope", lambda *_: None)
    monkeypatch.setattr(routes.Principal, "from_current_user", lambda *_: object())
    user = SimpleNamespace(tenant_id="tenant")
    result = await routes.explain_batch(
        routes.BatchExplainRequest(
            model_id="model", persona_id="persona", statements=statements, require_verdicts=require_verdicts,
        ), current_user=user,
    )
    assert reads.await_count == 1
    singles = []
    for statement in statements:
        try:
            await handle(routes.ExecuteRequest(model_id="model", raw_query=statement),
                         object(), persona_id="persona")
        except Exception:
            singles.append(False)
        else:
            singles.append(True)
    assert result.verdicts == singles == [True, False, False] + ([] if require_verdicts else [False])
    assert calls[:len(statements)] == [(sql, "persona") for sql in statements]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    HTTPException(status_code=503, detail="dependency unavailable"),
    HTTPException(status_code=422, detail={"error_type": "rls_cross_source_mapping"}),
    RuntimeError("database unavailable"),
])
async def test_required_batch_verdict_distinguishes_unavailability_from_refusal(monkeypatch, failure):
    """Bug-11867: a required verdict cannot turn a dependency fault into False."""
    async def handle(*args, **kwargs):
        raise failure

    async def tenant_db(_tenant):
        yield object()

    monkeypatch.setattr(qr_query_explain, "_handle_explain", handle)
    monkeypatch.setattr('shared.db.session.get_tenant_db', tenant_db)
    monkeypatch.setattr('shared.auth.project_access.load_authorized_model', AsyncMock())
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(return_value=None))
    monkeypatch.setattr(qr_middleware, "enforce_model_scope", lambda *_: None)
    monkeypatch.setattr(routes.Principal, "from_current_user", lambda *_: object())
    with pytest.raises(type(failure)) as result:
        await routes.explain_batch(routes.BatchExplainRequest(
            model_id="model", statements=["query"], require_verdicts=True,
        ), current_user=SimpleNamespace(tenant_id="tenant"))
    assert result.value is failure
