"""Bug-10480 / Bug-10486: row-security constraint violations reach the caller
as 409/422, not as a 500 "audit write failed".

The fail-closed audit write flushes the session; when the rule's own change
was still pending, a constraint violation surfaced inside the audit write and
was re-raised as AuditWriteError (500). Test escape: the API tests use a mock
session with no constraints. Guard: this file, which makes the rule's flush
raise the IntegrityError PostgreSQL would.
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from shared.db.models import Model, RowSecurityRule

from .conftest import async_gen_from, client, make_mock_db, make_model  # noqa: F401
from .test_row_security_api import PREFIX, _make_rule

pytestmark = pytest.mark.unit


def _region_dimension() -> MagicMock:
    """The rule's dimension is found, with its source column and connector."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = uuid.uuid4()
    result.one_or_none.return_value = ("region_code", "text", "postgresql")
    return result


def _integrity(constraint: str) -> IntegrityError:
    return IntegrityError("INSERT", {}, Exception(f'violates constraint "{constraint}"'))


def _failing_first_flush(constraint: str) -> AsyncMock:
    """The mutation's own flush violates ``constraint``; later flushes pass."""
    calls = {"n": 0}

    async def _flush(*_a, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _integrity(constraint)

    return AsyncMock(side_effect=_flush)


@pytest.mark.asyncio
async def test_patch_constraint_violation_returns_409_not_audit_500(client):
    db = make_mock_db()
    rule = _make_rule()

    async def _get(cls, obj_id, **_kw):
        if cls is Model:
            return make_model()
        if cls is RowSecurityRule:
            return rule
        return None

    db.get = AsyncMock(side_effect=_get)
    db.execute = AsyncMock(return_value=_region_dimension())
    db.flush = _failing_first_flush("uq_row_security_rules_model_name")

    with patch("src.api.row_security.get_tenant_db", async_gen_from(db)):
        resp = await client.patch(f"{PREFIX}/{rule.id}", json={"name": "taken"})

    assert resp.status_code == 409, resp.text
    db.rollback.assert_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_patch_unrelated_integrity_failure_is_not_a_name_conflict(client):
    db = make_mock_db()
    rule = _make_rule()

    async def _get(cls, obj_id, **_kw):
        return make_model() if cls is Model else rule if cls is RowSecurityRule else None

    db.get = AsyncMock(side_effect=_get)
    db.execute = AsyncMock(return_value=_region_dimension())
    db.flush = _failing_first_flush("unrelated_foreign_key")
    with patch("src.api.row_security.get_tenant_db", async_gen_from(db)):
        with pytest.raises(IntegrityError):
            await client.patch(f"{PREFIX}/{rule.id}", json={"name": "renamed"})

    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


async def _post_role_predicate(client, db):
    db.get = AsyncMock(return_value=make_model())
    db.execute = AsyncMock(return_value=_region_dimension())
    with patch("src.api.row_security.get_tenant_db", async_gen_from(db)):
        return await client.post(PREFIX, json={
            "name": "north-only",
            "dimension_path": "region.region_code",
            "rule_type": "role_predicate",
            "predicate_expression": "dimension_equals('region.region_code', 'NORTH')",
            "applies_to_roles": ["region_manager_north"],
        })


@pytest.mark.asyncio
async def test_create_name_clash_returns_409(client):
    db = make_mock_db()
    db.flush = _failing_first_flush("uq_row_security_rules_model_name")

    resp = await _post_role_predicate(client, db)

    assert resp.status_code == 409, resp.text
    assert "north-only" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_shape_violation_returns_422_message(client):
    """Bug-10325 promised handler guard: any other constraint is a malformed rule."""
    db = make_mock_db()
    db.flush = _failing_first_flush("row_security_rules_shape_check")

    resp = await _post_role_predicate(client, db)

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == (
        "The row-security rule does not match its rule type's required fields."
    )
