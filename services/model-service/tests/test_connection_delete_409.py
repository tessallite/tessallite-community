"""Test connection DELETE returns 409 when models depend on it.

Bug-7161: _get_connection_dependents now uses a single UNION ALL query
to check DataSource and DataTarget references atomically, so the test
mocks reflect 2 db.execute calls (combined check, then Model names)
instead of the previous 3 (DataSource, DataTarget, Model names).
"""
import pytest
from uuid import uuid4
from unittest.mock import AsyncMock, MagicMock

from src.api.connections import _get_connection_dependents


@pytest.mark.asyncio
async def test_no_dependents_returns_empty_list():
    db = AsyncMock()
    # Bug-7161: single combined query returns no model_ids.
    execute_result = MagicMock()
    execute_result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=execute_result)

    result = await _get_connection_dependents(db, uuid4(), project_id=uuid4())
    assert result == (False, [])


@pytest.mark.asyncio
async def test_datasource_dependent_returns_model_name():
    db = AsyncMock()
    mid = uuid4()
    # Bug-7161: first call is the combined UNION ALL query returning model_ids.
    combined_result = MagicMock()
    combined_result.scalars.return_value.all.return_value = [mid]
    # Second call fetches model display names.
    name_result = MagicMock()
    name_result.scalars.return_value.all.return_value = ["Sales Model"]
    db.execute = AsyncMock(side_effect=[combined_result, name_result])

    result = await _get_connection_dependents(db, uuid4(), project_id=uuid4())
    assert result == (True, ["Sales Model"])


@pytest.mark.asyncio
async def test_datatarget_dependent_included():
    db = AsyncMock()
    mid = uuid4()
    # Bug-7161: combined query picks up both DataSource and DataTarget refs.
    combined_result = MagicMock()
    combined_result.scalars.return_value.all.return_value = [mid]
    name_result = MagicMock()
    name_result.scalars.return_value.all.return_value = ["Finance Model"]
    db.execute = AsyncMock(side_effect=[combined_result, name_result])

    result = await _get_connection_dependents(db, uuid4(), project_id=uuid4())
    assert result == (True, ["Finance Model"])


# ---------------------------------------------------------------------------
# Bug-10204 (FMS-03): confirm=true is the client's consent signal. It never
# overrides the dependency guard, and an unconfirmed delete is refused.
# ---------------------------------------------------------------------------

def _delete_harness(dependents):
    from unittest.mock import patch

    project_id, connection_id = uuid4(), uuid4()
    conn = MagicMock(project_id=project_id, display_name="Sales DB",
                     connection_type="postgresql")
    db = AsyncMock()
    db.get = AsyncMock(return_value=conn)

    async def _tenant_db(_tenant):
        yield db

    user = MagicMock(tenant_id="customer-tenant", email="admin@test.local")
    patches = (
        patch("src.api.connections.get_tenant_db", _tenant_db),
        patch("src.api.connections._get_connection_dependents",
              AsyncMock(return_value=(bool(dependents), dependents))),
        patch("src.api.connections.audit_required", AsyncMock()),
    )
    return project_id, connection_id, user, db, patches


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [False, True])
async def test_referenced_connection_refused_even_when_confirmed(confirm):
    from fastapi import HTTPException
    from src.api.connections import delete_connection

    project_id, connection_id, user, db, patches = _delete_harness(["Sales Model"])
    with patches[0], patches[1], patches[2]:
        with pytest.raises(HTTPException) as exc_info:
            await delete_connection(project_id, connection_id, confirm, user)
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["dependent_models"] == ["Sales Model"]
    db.delete.assert_not_called()


@pytest.mark.asyncio
async def test_unconfirmed_delete_of_unused_connection_refused():
    from fastapi import HTTPException
    from src.api.connections import delete_connection

    project_id, connection_id, user, db, patches = _delete_harness([])
    with patches[0], patches[1], patches[2]:
        with pytest.raises(HTTPException) as exc_info:
            await delete_connection(project_id, connection_id, False, user)
    assert exc_info.value.status_code == 409
    assert "dependent_models" not in exc_info.value.detail
    db.delete.assert_not_called()


@pytest.mark.asyncio
async def test_confirmed_delete_of_unused_connection_removes_it():
    from src.api.connections import delete_connection

    project_id, connection_id, user, db, patches = _delete_harness([])
    with patches[0], patches[1], patches[2]:
        await delete_connection(project_id, connection_id, True, user)
    db.delete.assert_awaited_once()
    db.commit.assert_awaited_once()
