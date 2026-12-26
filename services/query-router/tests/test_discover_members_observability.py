"""Tests for discover-members observability on early-exit paths (Bug-5415).

Verifies that _handle_discover_members writes a QueryLog row with
status='error' when it early-returns empty on SemanticBindingError
or on no resolved dimensions — paths that previously had no
observability at all.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.ir.logical_query import SemanticBindingError


# ---------------------------------------------------------------------------
# Unit test for _log_discover_members_early_exit
# ---------------------------------------------------------------------------


class _FakeDB:
    def __init__(self):
        self.added: list = []
        self.committed = False

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True

    async def rollback(self):
        pass


@pytest.mark.asyncio
async def test_log_discover_members_early_exit_records_error():
    """Bug-5415: the helper must write a QueryLog row with status='error'."""
    from src.api.routes import _log_discover_members_early_exit
    from src.logging.query_logger import authenticated_query_actor

    db = _FakeDB()
    model_id = str(uuid.uuid4())
    with authenticated_query_actor("embed:viewer", display_identity="user@example.com"):
        await _log_discover_members_early_exit(
            db, model_id, "embed:viewer", "fp123", "region",
            error_type="binding_error",
            error_detail="Dimension 'region' not found",
        )
    assert len(db.added) == 1
    entry = db.added[0]
    assert entry.status == "error"
    assert entry.error_type == "binding_error"
    assert "region" in entry.error_detail
    assert entry.protocol == "discover_members"
    assert entry.user_identity == entry.actor_identity == "embed:viewer"
    assert entry.display_identity == "user@example.com"
    assert db.committed


# ---------------------------------------------------------------------------
# Integration: _handle_discover_members early-exit paths
# ---------------------------------------------------------------------------

def _user():
    return types.SimpleNamespace(
        user_id="user@example.com",
        tenant_id="test-tenant",
        email="user@example.com",
        role="member",
    )


@pytest.mark.asyncio
async def test_semantic_binding_error_logs_and_refuses_with_typed_422():
    """Bug-5415: a SemanticBindingError must persist a QueryLog row.
    Bug-10526: and then refuse with a typed 422, never an empty member list
    that reads as "this dimension has no members"."""
    from src.api.routes import DiscoverMembersRequest, _handle_discover_members

    model_id = str(uuid.uuid4())
    body = DiscoverMembersRequest(
        model_id=model_id,
        dimension_name="nonexistent",
        limit=None,  # Bug-9865: matches the real DiscoverMembersRequest
        persona_id=None,
    )

    log_calls: list[dict] = []

    async def _capture_log(db, mid, user, fp, dim, *, error_type, error_detail):
        log_calls.append({
            "model_id": mid,
            "error_type": error_type,
            "error_detail": error_detail,
        })

    db = AsyncMock()

    with (
        patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(side_effect=SemanticBindingError("Dimension 'nonexistent' not found"))),
        patch('src.api.discover_members._log_discover_members_early_exit', _capture_log),
    ):
        with pytest.raises(HTTPException) as exc:
            await _handle_discover_members(body, db, current_user=_user())

    assert exc.value.status_code == 422
    assert exc.value.detail["error_type"] == "binding_error"
    assert "nonexistent" in exc.value.detail["message"]
    assert len(log_calls) == 1
    assert log_calls[0]["error_type"] == "binding_error"


@pytest.mark.asyncio
async def test_fact_group_selection_failure_logs_and_refuses_with_typed_422():
    """Bug-10526: a FactGroup selection refusal after a successful bind is a
    typed 422 too, logged like the bind failure."""
    from src.api import routes
    from src.api.routes import _handle_discover_members

    body = routes.DiscoverMembersRequest(
        model_id=str(uuid.uuid4()), dimension_name="region", limit=None, persona_id=None,
    )
    log_calls: list[str] = []

    async def _capture_log(db, mid, user, fp, dim, *, error_type, error_detail):
        log_calls.append(error_type)

    bound = MagicMock()
    bound.resolved_dimensions = [MagicMock()]
    refusal = SemanticBindingError("several deployed FactGroups are not proven equivalent")
    with (
        patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
        patch('src.api.discover_members._augment_discover_with_display_column', AsyncMock(return_value=None)),
        patch('src.api.governed_query.select_governed_fact_group', AsyncMock(side_effect=refusal)),
        patch('src.api.discover_members._log_discover_members_early_exit', _capture_log),
    ):
        with pytest.raises(HTTPException) as exc:
            await _handle_discover_members(body, AsyncMock(), current_user=_user())

    assert exc.value.status_code == 422
    assert exc.value.detail == {
        "message": "several deployed FactGroups are not proven equivalent",
        "error_type": "binding_error",
    }
    assert log_calls == ["binding_error"]


@pytest.mark.asyncio
async def test_empty_resolved_dimensions_logs_and_returns_empty():
    """Bug-5415: when bind succeeds but resolves to zero dimensions,
    the early return must still log."""
    from src.api.routes import DiscoverMembersRequest, _handle_discover_members

    model_id = str(uuid.uuid4())
    body = DiscoverMembersRequest(
        model_id=model_id,
        dimension_name="phantom",
        limit=None,  # Bug-9865: matches the real DiscoverMembersRequest
        persona_id=None,
    )

    log_calls: list[dict] = []

    async def _capture_log(db, mid, user, fp, dim, *, error_type, error_detail):
        log_calls.append({
            "error_type": error_type,
            "error_detail": error_detail,
        })

    bound = MagicMock()
    bound.resolved_dimensions = []  # empty

    db = AsyncMock()

    with (
        patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
        patch('src.api.discover_members._log_discover_members_early_exit', _capture_log),
    ):
        resp = await _handle_discover_members(body, db, current_user=_user())

    assert resp.members == []
    assert len(log_calls) == 1
    assert log_calls[0]["error_type"] == "no_resolved_dimensions"


@pytest.mark.asyncio
async def test_typed_source_resolution_refusal_keeps_its_status():
    """Bug-8524: member discovery on a model with no usable source is the
    typed 400 the source chooser raised, logged once by its own type, not a
    502 "Failed to query members"."""
    import src.api.routed_execution as qr_routed_execution

    from src.api import routes
    from src.api.routes import _handle_discover_members
    from src.ir.logical_query import RouteDecision

    body = routes.DiscoverMembersRequest(
        model_id=str(uuid.uuid4()), dimension_name="region", limit=None, persona_id=None,
    )
    refusal = {
        "error_code": "NO_SOURCE_RESOLVABLE",
        "detail": "No data source configured for model m.",
    }
    bound = MagicMock()
    bound.resolved_dimensions = [MagicMock()]
    log_mock = AsyncMock(return_value=None)
    with (
        patch('src.security.persona_gate.bind_query_with_persona_surface', AsyncMock(return_value=bound)),
        patch('src.security.persona_gate.apply_persona_gate', AsyncMock(return_value=None)),
        patch('src.api.discover_members._augment_discover_with_display_column', AsyncMock(return_value=None)),
        patch('src.api.governed_query.select_governed_fact_group', AsyncMock(return_value=None)),
        patch('src.routing.router.route_query', AsyncMock(return_value=RouteDecision(route_type='source', rewritten_query='SELECT 1', reason='source'))),
        patch.object(
            qr_routed_execution, "execute_routed_query",
            AsyncMock(side_effect=HTTPException(status_code=400, detail=refusal)),
        ),
        patch('src.api.query_failure_log._log_query_failure', log_mock),
    ):
        with pytest.raises(HTTPException) as exc:
            await _handle_discover_members(body, AsyncMock(), current_user=_user())

    assert exc.value.status_code == 400
    assert exc.value.detail == refusal
    assert exc.value._tessallite_failure_logged is True
    assert log_mock.await_count == 1
    assert log_mock.await_args.args[6] == "no_source_resolvable"
