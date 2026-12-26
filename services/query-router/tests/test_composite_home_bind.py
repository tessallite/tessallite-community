"""The composite home measure uses the same bind verdict in discovery and execute."""
from __future__ import annotations

import asyncio
import types
import uuid
from collections import OrderedDict
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from shared.security.predicate_compiler import RowSecurityCompileError
from src.ir.logical_query import SemanticBindingError, DeployedSnapshotUnavailableError

from src.api import field_surface, routes

import shared.auth.middleware as qr_middleware
import src.security.persona_gate as qr_persona_gate


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,expected", [
    (HTTPException(status_code=403, detail="persona refused"), 200),
    (HTTPException(status_code=422, detail="cannot bind operand"), 200),
    (HTTPException(status_code=503, detail="dependency unavailable"), 503),
    (TimeoutError("metadata timed out"), 500),
    (SQLAlchemyError("metadata database failed"), 500),
    (RowSecurityCompileError("bad policy"), 500),
    (DeployedSnapshotUnavailableError("snapshot unavailable"), 500),
    (SemanticBindingError("operand not bindable"), 200),
    (asyncio.CancelledError(), None),
    (HTTPException(status_code=422, detail={"error_type": "row_security_misconfigured"}), 422),
    (HTTPException(status_code=422, detail={"error_type": "rls_cross_source_mapping"}), 422),
])
async def test_composite_catalogue_distinguishes_operand_refusal_from_unavailability(monkeypatch, fault, expected):
    """Bug10574: unknown child authority cannot become a smaller successful list.

    Native/home projections are isolated here; the real semantic-program
    preparation reaches its model-read I/O boundary, where the fault occurs.
    Real PostgreSQL composite bind/retry acceptance lives in the integration home.
    """
    import httpx
    from fastapi import FastAPI
    from src.composition import semantic_program
    from test_phase3_composition_preparation import _program_fixture

    selected, model, _foreign, shape, *_ = _program_fixture()
    selected.declaration.update(ordinary_derived=True, composite_measures=[{"name": "value", "default_agg": "sum"}])
    composite_id = str(uuid.uuid4())
    shape.measures.append(types.SimpleNamespace(id=composite_id, name="value", measure_type="composite", default_agg="sum"))
    user = types.SimpleNamespace(tenant_id="tenant", email="user@example.test", role="viewer")
    principal = routes.Principal(user_identity=user.email)
    policy_rows = Mock()
    policy_rows.all.return_value = []
    policy_rows.mappings.return_value = policy_rows

    async def tenant_db(_tenant):
        yield types.SimpleNamespace(execute=AsyncMock(return_value=policy_rows))

    monkeypatch.setattr("src.api.field_surface._field_surface_cache", OrderedDict())
    monkeypatch.setattr("shared.db.session.get_tenant_db", tenant_db)
    monkeypatch.setattr(qr_middleware, "enforce_model_scope", lambda *_: None)
    monkeypatch.setattr(routes.Principal, "from_current_user", lambda *_: principal)
    monkeypatch.setattr('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=model))
    monkeypatch.setattr(qr_persona_gate, "resolve_execution_persona", AsyncMock(return_value=None))
    monkeypatch.setattr('src.routing.router._persona_restricted_column_ids', AsyncMock(return_value=frozenset()))
    monkeypatch.setattr('src.semantic.snapshot_resolver.resolve_deployed_shape', AsyncMock(return_value=shape))
    native = AsyncMock(return_value=routes.FieldSurface(measures=["native"], measure_names=["native"], dimensions=[], hierarchies=[]))
    monkeypatch.setattr('src.api.field_surface._native_field_surface', native)
    monkeypatch.setattr('src.semantic.ordinary_programs.resolve_ordinary_composite_measure_program', AsyncMock(return_value=selected))
    monkeypatch.setattr('src.api.governed_query.bind_composition_fields', AsyncMock())
    child_read = AsyncMock(side_effect=fault)
    monkeypatch.setattr(semantic_program, "load_authorized_model", child_read)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    endpoint = next(route for route in routes.router.routes if route.endpoint is routes.model_field_surface)
    app.dependency_overrides[endpoint.dependant.dependencies[0].call] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client:
        if isinstance(fault, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await client.get(f"/api/v1/models/{model.id}/field-surface")
            return
        response = await client.get(f"/api/v1/models/{model.id}/field-surface")
    assert child_read.await_count == 1  # the actual preparation reached its authority read
    assert response.status_code == expected
    if expected == 200:
        assert response.json()["measures"] == ["native"]
    # Native proof reuse is independent of the live composite verdict.
    assert native.await_count == 1
    assert next(iter(field_surface._field_surface_cache.values())).measures == ["native"]
