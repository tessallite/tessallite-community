"""pocket.max_rows refusal for new and edited manual pockets.

Owner decision 2026-11-08: "refuse future pockets , keep these". A manual
pocket is not built at create time, so its row count is measured by the pocket
cardinality owner (a governed COUNT over the defining SQL, under the identity
refresh builds with) and compared with pocket.max_rows before anything is stored.
"""
from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from shared.db.models import Model, PocketDefinition
from src.api import _pocket_size

from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, async_gen_from, client, make_mock_db  # noqa: F401
from .test_pockets_api import AUTH_HEADERS, PREFIX, _router_response

pytestmark = pytest.mark.unit

SQL = "SELECT * FROM modely WHERE country_code = 'GB'"


@asynccontextmanager
async def _no_system_session():
    yield None


def _limit(max_rows):
    return (
        patch.object(_pocket_size, "get_setting", AsyncMock(return_value=max_rows)),
        patch.object(_pocket_size, "SystemSessionLocal", _no_system_session),
        patch.object(_pocket_size, "system_snapshot_get", MagicMock(return_value=30)),
    )


def _router_rows(rows):
    """The governed maintenance query's (rows, columns) answer."""
    return AsyncMock(return_value=(rows, ["__pocket_rows"]))


def _counting(count):
    return _router_rows([{"__pocket_rows": count}])


async def _refuse(execute, max_rows, *, tenant_id="acme", bearer=None):
    a, b, c = _limit(max_rows)
    with a, b, c, patch("shared.pocket.cardinality.execute_maintenance_query", execute):
        await _pocket_size.refuse_pocket_over_row_limit(
            object(), TEST_MODEL_ID, SQL, tenant_id=tenant_id, bearer=bearer,
        )


async def test_a_pocket_over_the_row_limit_is_refused_with_its_size():
    execute = _counting(5001)
    with pytest.raises(HTTPException) as refused:
        await _refuse(execute, 5000)
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "POCKET_TOO_LARGE"
    assert (refused.value.detail["row_count"], refused.value.detail["max_rows"]) == (5001, 5000)
    # The size is a governed COUNT over the pocket's own SQL.
    counted_sql = execute.await_args.args[1]
    assert "count(" in counted_sql.lower() and "country_code" in counted_sql


async def test_the_size_is_counted_under_the_refresh_identity_not_the_modeller():
    """Bug-13307: the modeller's row security must not shrink the count."""
    import base64
    import json

    from shared.auth.service_principal import SCOPE_POCKET_REFRESH

    execute = _counting(10)
    await _refuse(execute, 5000, tenant_id="acme")
    payload = execute.await_args.args[2].split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert (claims["tenant_id"], claims["service_principal"]) == ("acme", "pocket-refresh")
    assert SCOPE_POCKET_REFRESH in claims["service_scopes"]

    from shared.pocket.refresh import _mint_service_token

    creator_id = uuid.uuid4()
    creator_bearer = _mint_service_token("acme", creator_id)
    await _refuse(execute, 5000, tenant_id="acme", bearer=creator_bearer)
    assert execute.await_args.args[2] == creator_bearer


@pytest.mark.parametrize("rows", [[], [{"other": 3}], [{"__pocket_rows": None}]])
async def test_a_count_without_a_measured_value_is_refused(rows):
    """Bug-13307: an empty or malformed count is unknown, not 0 rows."""
    with pytest.raises(HTTPException) as refused:
        await _refuse(_router_rows(rows), 5000)
    assert refused.value.detail["code"] == "POCKET_SIZE_UNKNOWN"


async def test_a_pocket_at_the_row_limit_is_accepted():
    await _refuse(_counting(5000), 5000)


async def test_a_pocket_whose_size_cannot_be_measured_is_refused():
    with pytest.raises(HTTPException) as refused:
        await _refuse(AsyncMock(side_effect=ValueError("router refused")), 5000)
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "POCKET_SIZE_UNKNOWN"


async def test_a_disabled_ceiling_measures_nothing():
    execute = _counting(10**9)
    await _refuse(execute, 0)
    execute.assert_not_awaited()


async def test_create_refuses_an_oversized_pocket_before_storing_it(client):  # noqa: F811
    db = make_mock_db()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
                                  display_name="Model Y", seed="deadbeef")
    target_id = uuid.uuid4()
    target = types.SimpleNamespace(id=target_id, model_id=TEST_MODEL_ID)

    async def _get(cls, obj_id):
        from shared.db.models import DataTarget
        if cls is Model:
            return model
        return target if cls is DataTarget and str(obj_id) == str(target_id) else None

    db.get = AsyncMock(side_effect=_get)
    a, b, c = _limit(5000)
    with a, b, c, \
         patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets.resolve_pocket_creator_id", AsyncMock(return_value=uuid.uuid4())), \
         patch("src.api._persona_scope.resolve_effective_persona", AsyncMock(return_value=None)), \
         patch("src.api.pockets.pocket_creator_requires_idp_subject", AsyncMock(return_value=False)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=_router_response())), \
         patch("src.api.pockets._pocket_combo_error", AsyncMock(return_value=None)), \
         patch("shared.pocket.cardinality.execute_maintenance_query", _counting(11823)):
        resp = await client.post(
            PREFIX,
            json={"target_id": str(target_id), "defining_sql": SQL, "refresh_policy": "manual", "ttl_days": 14},
            headers=AUTH_HEADERS,
        )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "POCKET_TOO_LARGE"
    assert not any(isinstance(call.args[0], PocketDefinition) for call in db.add.call_args_list)
