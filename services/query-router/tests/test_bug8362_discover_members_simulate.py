"""Bug-8362: ``/discover/members`` honours admin simulate-as.

An admin previewing "view as another user" must get the member list that
user would get: persona resolved for the SIMULATED identity and row security
applied with the SIMULATED principal, exactly as ``/execute`` and
``/explain`` do. Simulation stays admin-only and never widens access.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import routes

import shared.auth.middleware as qr_middleware
import src.api.discover_members as qr_discover_members
import src.security.persona_gate as qr_persona_gate

_MODEL_ID = str(uuid.uuid4())


def _user(role: str, *, is_embed: bool = False) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        user_id="admin@example.test", email="admin@example.test",
        tenant_id="tenant-1", role=role, roles=[role], groups=[], claims={},
        is_embed=is_embed, account_id=None,
    )


def _body() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        model_id=_MODEL_ID, dimension_name="Region", limit=None, persona_id=None,
    )


def _db_generator(db):
    async def _generate(*_args, **_kwargs):
        yield db
    return _generate


async def _call(user, **headers):
    resolve = AsyncMock(return_value=None)
    handle = AsyncMock(return_value="members")
    db = AsyncMock(spec=AsyncSession)
    db.execute.return_value = Mock(scalar_one_or_none=Mock(return_value=None))
    model = types.SimpleNamespace(id=uuid.UUID(_MODEL_ID), project_id=uuid.uuid4())
    with (
        patch.object(qr_middleware, "enforce_model_scope"),
        patch('shared.db.session.get_tenant_db', _db_generator(db)),
        patch('shared.auth.project_access.load_authorized_model', AsyncMock(return_value=model)),
        patch.object(qr_persona_gate, "resolve_execution_persona", resolve),
        patch.object(qr_discover_members, "_handle_discover_members", handle),
    ):
        result = await routes.discover_members(_body(), user, **headers)
    return result, resolve, handle


@pytest.mark.asyncio
async def test_admin_simulation_applies_the_simulated_persona_and_principal():
    _, resolve, handle = await _call(
        _user("tenant_admin"),
        x_simulate_principal="viewer@example.test",
        x_simulate_roles="analyst",
        x_simulate_groups="emea",
    )
    persona_user = resolve.call_args.kwargs["current_user"]
    assert persona_user.email == "viewer@example.test"
    assert persona_user.role == "viewer"  # never the admin's own tier
    principal = handle.call_args.kwargs["principal"]
    assert principal.user_identity == "viewer@example.test"
    assert principal.roles == frozenset({"analyst"})
    assert principal.groups == frozenset({"emea"})


@pytest.mark.asyncio
async def test_without_headers_the_real_caller_is_used():
    user = _user("member")
    _, resolve, handle = await _call(user)
    assert resolve.call_args.kwargs["current_user"] is user
    assert handle.call_args.kwargs["principal"].user_identity == "admin@example.test"


@pytest.mark.asyncio
@pytest.mark.parametrize("user", [_user("member"), _user("tenant_admin", is_embed=True)])
async def test_simulation_is_refused_for_non_admins_and_embed_sessions(user):
    with pytest.raises(HTTPException) as refused:
        await _call(user, x_simulate_principal="someone@example.test")
    assert refused.value.status_code == 403
