from __future__ import annotations

import base64
import json
import types
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError, InvalidRequestError

from shared.db.models import Model, PocketDefinition, PocketPredicate, PocketRefreshPolicy

from .conftest import (
    audit_records,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    TEST_TENANT,
    async_gen_from,
    client,
    make_mock_db,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/pockets"
AUTH_HEADERS = {"Authorization": "Bearer test-token"}


@pytest.fixture(autouse=True)
def _pocket_within_row_limit():
    """These cases test other create/edit rules; the pocket.max_rows refusal has
    its own cases in test_pocket_row_limit.py."""
    with patch("src.api.pockets.refuse_pocket_over_row_limit", AsyncMock(return_value=None)), patch(
        "src.api.pockets.resolve_pocket_creator_id", AsyncMock(return_value=uuid.UUID(int=77)), create=True,
    ), patch(
        "src.api.pockets.pocket_creator_requires_idp_subject", AsyncMock(return_value=False), create=True,
    ), patch(
        "src.api._persona_scope.resolve_effective_persona", AsyncMock(return_value=None),
    ):
        yield


def _result_with(items):
    return types.SimpleNamespace(
        scalars=lambda: types.SimpleNamespace(all=lambda: items),
    )


def _router_response(**overrides) -> dict:
    base = {
        "ok": True,
        "errors": [],
        "select_star": True,
        "from_tables": ["modely"],
        "has_complex_sql": False,
        "has_unresolvable_where": False,
        "grain": [],
        "query_fingerprint": "abc123",
        "filters": [{"dimension_name": "country_code", "operator": "eq", "value": "GB"}],
        "limit": None,
        "offset": None,
        "has_distinct": False,
    }
    base.update(overrides)
    return base


def _token_claims(token: str) -> dict:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


async def _edit_as_another_creator(client, *, creator_id, creator_validation,
                                   incremental_column=None, payload=None):
    from src.api import pockets

    db = make_mock_db()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely")
    pocket = PocketDefinition(
        id=uuid.uuid4(), model_id=TEST_MODEL_ID, created_by=creator_id,
        target_id=uuid.uuid4(), physical_table_name="pocket_test",
        defining_sql="SELECT * FROM modely", query_fingerprint="old",
        predicate_set_hash="old", refresh_policy="manual", ttl_days=14,
        status="fresh", incremental_column=incremental_column,
    )
    db.get = AsyncMock(return_value=pocket)
    result = MagicMock()
    result.scalar_one.return_value = _pocket_response_stub([])
    db.execute = AsyncMock(return_value=result)
    validation_tokens = []

    async def validate(_model_id, sql, bearer, **_kwargs):
        validation_tokens.append(bearer)
        claims = _token_claims(bearer) if bearer != "test-token" else {}
        result = creator_validation(claims, sql) if payload is not None else creator_validation(claims)
        if isinstance(result, Exception):
            raise result
        return result

    count = AsyncMock(return_value=None)
    with (
        patch.object(pockets, "get_tenant_db", async_gen_from(db)),
        patch.object(pockets, "ensure_model_in_project", AsyncMock(return_value=model)),
        patch.object(pockets, "_validate_via_router", AsyncMock(side_effect=validate)),
        patch.object(pockets, "refuse_pocket_over_row_limit", count),
        patch.object(pockets, "acquire_model_definition_lock", AsyncMock()),
    ):
        response = await client.patch(
            f"{PREFIX}/{pocket.id}",
            json=payload or {"defining_sql": "SELECT * FROM modely WHERE private_amount > 0"},
            headers=AUTH_HEADERS,
        )
    return response, db, pocket, validation_tokens, count


@pytest.mark.asyncio
async def test_cross_user_edit_refuses_column_hidden_from_creator(client):
    creator_id = uuid.uuid4()

    def creator_validation(claims):
        if claims.get("pocket_creator_id") == str(creator_id):
            return _router_response(ok=False, error_type="pocket_creator_access_revoked",
                errors=["Pocket creator lost access to column private_amount"])
        return _router_response()

    response, db, pocket, _, count = await _edit_as_another_creator(
        client, creator_id=creator_id, creator_validation=creator_validation,
    )
    assert response.status_code == 422, response.text
    assert "Pocket creator" in str(response.json()["detail"])
    assert "private_amount" in str(response.json()["detail"])
    assert pocket.defining_sql == "SELECT * FROM modely"
    assert pocket.created_by == creator_id
    db.commit.assert_not_awaited()
    count.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'"},
    {"incremental_lookback_hours": 6},
])
async def test_edit_revalidates_existing_watermark_for_creator(client, payload):
    """A SQL-only or lookback-only edit re-binds the kept watermark as the creator."""
    creator_id = uuid.uuid4()

    def creator_validation(claims, sql):
        if '"txn_ts"' in sql and claims.get("pocket_creator_id") == str(creator_id):
            return _router_response(ok=False, errors=["column txn_ts is not readable"])
        return _router_response()

    response, db, pocket, _, _count = await _edit_as_another_creator(
        client, creator_id=creator_id, creator_validation=creator_validation,
        incremental_column="txn_ts", payload=payload,
    )
    assert response.status_code == 422, response.text
    assert "incremental_column" in str(response.json()["detail"])
    assert pocket.defining_sql == "SELECT * FROM modely"
    assert pocket.incremental_column == "txn_ts"
    assert pocket.created_by == creator_id
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_cross_user_edit_within_creator_access_is_saved(client):
    creator_id = uuid.uuid4()
    response, db, pocket, validation_tokens, count = await _edit_as_another_creator(
        client, creator_id=creator_id, creator_validation=lambda _claims: _router_response(),
    )
    assert response.status_code == 200, response.text
    assert _token_claims(validation_tokens[0])["pocket_creator_id"] == str(creator_id)
    assert _token_claims(count.await_args.kwargs["bearer"])["pocket_creator_id"] == str(creator_id)
    assert pocket.created_by == creator_id
    assert pocket.defining_sql == "SELECT * FROM modely WHERE private_amount > 0"
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_technical_pocket_edit_uses_technical_creator_context(client):
    response, db, pocket, validation_tokens, count = await _edit_as_another_creator(
        client, creator_id=None, creator_validation=lambda _claims: _router_response(),
    )
    assert response.status_code == 200, response.text
    assert "pocket_creator_id" in _token_claims(validation_tokens[0])
    assert _token_claims(validation_tokens[0])["pocket_creator_id"] is None
    assert _token_claims(count.await_args.kwargs["bearer"])["pocket_creator_id"] is None
    assert pocket.created_by is None
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason, expected", [
    ("Pocket creator account was deleted or disabled", "deleted or disabled"),
    ("Pocket refresh cannot use IdP groups or claims", "IdP"),
])
async def test_cross_user_edit_refuses_unrefreshable_creator(client, reason, expected):
    from shared.security.predicate_compiler import POCKET_IDP_SUBJECT_REASON

    creator_id = uuid.uuid4()
    refusal = POCKET_IDP_SUBJECT_REASON if expected == "IdP" else reason
    response, db, pocket, _, count = await _edit_as_another_creator(
        client, creator_id=creator_id,
        creator_validation=lambda claims: (
            ValueError(refusal) if claims.get("pocket_creator_id") == str(creator_id)
            else _router_response()
        ),
    )
    assert response.status_code == 422, response.text
    assert expected in str(response.json()["detail"])
    if expected == "IdP":
        assert response.json()["detail"]["code"] == "POCKET_IDP_SUBJECT_UNAVAILABLE"
    assert pocket.defining_sql == "SELECT * FROM modely"
    assert pocket.created_by == creator_id
    db.commit.assert_not_awaited()
    count.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["create", "patch", "compound"])
@pytest.mark.parametrize("idp_dependent", [True, False])
async def test_pocket_definition_refuses_idp_subject_but_accepts_role_rules(client, entry, idp_dependent):
    """Bug-13277: every writer refuses IdP rules and accepts role-only rules."""
    from src.api import pockets
    from shared.db.models import DataTarget

    db = make_mock_db()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely", seed="abc")
    pocket = PocketDefinition(
        id=uuid.uuid4(), model_id=TEST_MODEL_ID, target_id=uuid.uuid4(),
        physical_table_name="pocket_test", defining_sql="SELECT * FROM modely",
        query_fingerprint="old", predicate_set_hash="old", refresh_policy="manual",
        ttl_days=14, status="fresh",
    )
    async def get(cls, _id):
        if cls is PocketDefinition:
            return pocket
        if cls is DataTarget:
            return types.SimpleNamespace(id=pocket.target_id, model_id=TEST_MODEL_ID)
        return None

    db.get = AsyncMock(side_effect=get)
    result = MagicMock()
    result.scalar_one.return_value = _pocket_response_stub([])
    result.scalar_one_or_none.return_value = None
    result.first.return_value = (uuid.uuid4(),)
    db.execute = AsyncMock(return_value=result)
    sql = "SELECT * FROM modely WHERE country_code = 'GB'"

    async def validate(_model_id, _sql, bearer, **_kwargs):
        if entry != "create" and idp_dependent and bearer != "test-token":
            from shared.security.predicate_compiler import POCKET_IDP_SUBJECT_REASON
            raise ValueError(POCKET_IDP_SUBJECT_REASON)
        return _router_response()

    with (
        patch.object(pockets, "get_tenant_db", async_gen_from(db)),
        patch.object(pockets, "ensure_model_in_project", AsyncMock(return_value=model)),
        patch.object(pockets, "_validate_via_router", AsyncMock(side_effect=validate)),
        patch.object(pockets, "_pocket_combo_error", AsyncMock(return_value=None)),
        patch.object(pockets, "_resolve_effective_pocket_budget", AsyncMock(return_value=None)),
        patch.object(pockets, "acquire_model_definition_lock", AsyncMock()),
        patch.object(pockets, "system_snapshot_get", return_value=["manual", "schedule"]),
        patch("src.api._persona_scope.resolve_effective_persona", AsyncMock(
            return_value=types.SimpleNamespace(bypass_row_security=False))),
        patch.object(pockets, "pocket_creator_requires_idp_subject", AsyncMock(return_value=idp_dependent), create=True),
    ):
        if entry == "create":
            response = await client.post(PREFIX, json={
                "target_id": str(pocket.target_id), "defining_sql": sql,
                "refresh_policy": "manual", "ttl_days": 14,
            }, headers=AUTH_HEADERS)
        elif entry == "patch":
            response = await client.patch(f"{PREFIX}/{pocket.id}", json={
                "defining_sql": sql,
            }, headers=AUTH_HEADERS)
        else:
            response = await client.post(f"{PREFIX}/{pocket.id}/compound-edit", json={
                "definition": {"defining_sql": sql},
                "policy": {"is_enabled": False},
            }, headers=AUTH_HEADERS)
    if idp_dependent:
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "POCKET_IDP_SUBJECT_UNAVAILABLE"
        assert "IdP" in response.json()["detail"]["message"]
        db.commit.assert_not_awaited()
    else:
        assert response.status_code == (201 if entry == "create" else 200), response.text
        db.commit.assert_awaited_once()


def test_bug11087_governing_predicate_keeps_a_valid_subset_legal():
    from src.api.pockets import _check_pocket_structure

    validation = _router_response(filters=[
        {"dimension_name": "country_code", "operator": "eq", "value": "GB"},
    ])
    assert _check_pocket_structure(validation, "modely") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["create", "patch", "compound"])
@pytest.mark.parametrize("column, accepted", [
    ("updated_at", True), ("unknown_time", False), ("foreign_time", False),
    ("amount", False), ("hidden_time", True), ("last_updated", True),
])
async def test_pocket_writes_validate_watermark_on_own_model(
    client, method, column, accepted,
):
    """Bug-9139/11835: validate the bound temporal output and preserve its name."""
    from shared.db.models import DataTarget

    db = make_mock_db()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID,
                                  slug="modely", seed="g15")
    target_id, pocket_id = uuid.uuid4(), uuid.uuid4()
    pocket = _pocket_response_stub([])
    pocket.id, pocket.model_id, pocket.incremental_column = pocket_id, TEST_MODEL_ID, None
    target = types.SimpleNamespace(id=target_id, model_id=TEST_MODEL_ID)

    async def get(cls, obj_id):
        return {Model: model, PocketDefinition: pocket, DataTarget: target}.get(cls)

    async def execute(stmt, *args, **kwargs):
        result = MagicMock()
        result.scalar_one.return_value = pocket
        result.scalar_one_or_none.return_value = None
        return result

    db.get = AsyncMock(side_effect=get)
    db.execute = AsyncMock(side_effect=execute)
    async def validate(_model_id, sql, _bearer):
        # The router owns name resolution/type metadata. Its real bind, alias
        # projection and unrelated hidden-column control live in its suite.
        from sqlglot import parse_one
        selected = parse_one(sql, read="postgres")
        if selected.expressions[0].name == "*":
            return _router_response()
        assert selected.expressions[0].name == column
        assert selected.args["from_"].this.name == "modely"
        types_by_output = {"updated_at": "timestamp with time zone", "last_updated": "timestamp with time zone",
                           "amount": "numeric", "hidden_time": "date"}
        return _router_response(ok=column in types_by_output,
            requested_dimensions=[column] if column in types_by_output else [],
            dimension_types={column: types_by_output[column]} if column in types_by_output else {})

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(side_effect=validate)), \
         patch("src.api.pockets._pocket_combo_error", AsyncMock(return_value=None)), \
         patch("src.api.pockets._resolve_effective_pocket_budget", AsyncMock(return_value=None)), \
         patch("src.api.pockets.system_snapshot_get", return_value=["manual", "schedule"]):
        if method == "create":
            response = await client.post(PREFIX, json={
                "target_id": str(target_id), "defining_sql": "SELECT * FROM modely",
                "refresh_policy": "manual", "incremental_column": column,
            }, headers=AUTH_HEADERS)
        elif method == "patch":
            response = await client.patch(f"{PREFIX}/{pocket_id}", json={
                "incremental_column": column,
            }, headers=AUTH_HEADERS)
        else:
            response = await client.post(f"{PREFIX}/{pocket_id}/compound-edit", json={
                "definition": {"incremental_column": column}, "policy": {"is_enabled": False},
            }, headers=AUTH_HEADERS)
    assert response.status_code == ((201 if method == "create" else 200) if accepted else 422), response.text
    if accepted:
        if method == "create":
            created = [call.args[0] for call in db.add.call_args_list
                       if isinstance(call.args[0], PocketDefinition)]
            assert len(created) == 1 and created[0].incremental_column == column
        else:
            assert pocket.incremental_column == column
        db.commit.assert_awaited_once()
        # Bug-13781: every saved pocket change names who made it.
        [record] = audit_records(db)
        assert record.action == ("pocket.create" if method == "create" else "pocket.update")
        assert record.actor_email == "user@example.com"
    else:
        assert "incremental_column" in response.text
        db.commit.assert_not_called()
        assert audit_records(db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["missing_types", "empty_type", "transport"])
async def test_watermark_type_resolution_unavailable_is_retryable(unavailable):
    from fastapi import HTTPException
    from src.api import pockets
    from shared.pocket.refresh import RouterUnavailableError

    validator = AsyncMock(return_value=_router_response(requested_dimensions=["last_updated"]))
    if unavailable == "empty_type":
        validator.return_value["dimension_types"] = {"last_updated": ""}
    if unavailable == "transport":
        validator.side_effect = RouterUnavailableError("router unavailable")
    with patch.object(pockets, "_validate_via_router", validator):
        with pytest.raises(HTTPException) as raised:
            await pockets._validate_incremental_column(
                types.SimpleNamespace(id=TEST_MODEL_ID, slug="modely"), "last_updated", "bearer",
            )
    assert raised.value.status_code == 503


@pytest.mark.asyncio
async def test_list_pockets_rejects_wrong_project_scope(client):
    db = make_mock_db()
    wrong_model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id="different-project")

    async def _get(cls, obj_id):
        if cls is Model and str(obj_id) == str(TEST_MODEL_ID):
            return wrong_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)):
        resp = await client.get(PREFIX)

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Model not found"


@pytest.mark.asyncio
@pytest.mark.parametrize("storage", [100, None])
async def test_pocket_metrics_returns_expected_shape(client, storage):
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    now = datetime.now(timezone.utc)
    pockets = [
        types.SimpleNamespace(
            id="p1",
            physical_table_name="pocket_a",
            status="fresh",
            hit_count=8,
            ttl_days=14,
            time_saved_ms_total=1200,
            storage_bytes=storage,
            target_schema="pockets",
            retired_at=None,
            last_access_at=now,
            # F-005-22: fresh pocket that HAS matched since its last refresh, so
            # it does not count toward zero_match_fresh and the skip-reason query
            # is not fired (keeps the two-execute mock below intact).
            last_refresh_at=now,
            last_match_at=now,
        ),
        types.SimpleNamespace(
            id="p2",
            physical_table_name="pocket_b",
            status="stale",
            hit_count=1,
            ttl_days=14,
            time_saved_ms_total=50,
            storage_bytes=0,
            retired_at=now,
            last_access_at=now,
            last_refresh_at=now,
            last_match_at=now,
        ),
    ]

    async def _get(cls, obj_id):
        if cls is Model and str(obj_id) == str(TEST_MODEL_ID):
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    # F-005-08: the metrics endpoint now runs two queries — the pocket select,
    # then a route_type count over QueryLog to compute the genuine hit RATIO
    # (pocket-routed queries / all queries). Mock both in order.
    route_counts = types.SimpleNamespace(
        all=lambda: [("pocket", 3), ("source", 7)],
    )
    calls = {"n": 0}

    async def _execute(_stmt):
        calls["n"] += 1
        if calls["n"] == 1:
            return _result_with(pockets)
        if calls["n"] == 2:
            return types.SimpleNamespace(scalar_one=lambda: storage)
        if calls["n"] == 3:
            return []
        return route_counts

    db.execute = _execute

    # An unknown size whose target cannot report it stays unknown (Bug-11384).
    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
            patch("shared.pocket.budget._usage_with_measured_sizes", new=AsyncMock(return_value=None)):
        resp = await client.get(f"{PREFIX}/metrics")

    assert resp.status_code == 200
    data = resp.json()
    assert data["total_pockets"] == 1
    assert data["fresh_pockets"] == 1
    assert data["retired_pockets"] == 1
    assert data["pocket_storage_bytes"] == storage
    assert "top_pockets" in data
    assert [p["pocket_id"] for p in data["top_pockets"]] == ["p1"]
    # F-005-08: hit ratio is pocket queries / all queries (3/10 = 0.3), a
    # fraction in [0,1] — NOT total hits / pocket count (which was 9/2 = 4.5).
    assert data["pocket_hit_rate"] == pytest.approx(0.3)
    assert data["pocket_time_saved_ms"] is None


@pytest.mark.asyncio
async def test_pocket_metrics_zero_match_signal(client):
    """F-005-22: a fresh pocket that has not matched since its last refresh is
    counted in zero_match_fresh_pockets and triggers the top-skip-reason query."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    older = datetime(2020, 1, 1, tzinfo=timezone.utc)
    newer = datetime(2020, 2, 1, tzinfo=timezone.utc)
    pockets = [
        types.SimpleNamespace(
            id="p1", physical_table_name="pocket_a", status="fresh",
            hit_count=0, ttl_days=14, time_saved_ms_total=0, storage_bytes=100,
            retired_at=None, last_access_at=None,
            # refreshed AFTER its last match (or never matched) => zero-match.
            last_refresh_at=newer, last_match_at=older,
        ),
    ]

    async def _get(cls, obj_id):
        if cls is Model and str(obj_id) == str(TEST_MODEL_ID):
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    route_counts = types.SimpleNamespace(all=lambda: [("source", 5)])
    skip_top = types.SimpleNamespace(first=lambda: ("no_tenant_filter", 4))
    calls = {"n": 0}

    async def _execute(_stmt):
        calls["n"] += 1
        if calls["n"] == 1:
            return _result_with(pockets)   # pocket select
        if calls["n"] == 2:
            return types.SimpleNamespace(scalar_one=lambda: 100)
        if calls["n"] == 3:
            return []
        if calls["n"] == 4:
            return route_counts            # route_type counts
        return skip_top                    # top skip reason

    db.execute = _execute

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)):
        resp = await client.get(f"{PREFIX}/metrics")

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["zero_match_fresh_pockets"] == 1
    assert data["top_skip_reason"] == "no_tenant_filter"
    assert data["top_skip_count"] == 4
    # the single top pocket is flagged as not matched since refresh
    assert data["top_pockets"][0]["matched_since_refresh"] is False


@pytest.mark.asyncio
async def test_metrics_count_pockets_by_lifecycle_status_only(client):
    """A population verdict belongs to one query's plan, not to the pocket
    (Bug-13643): a fresh pocket that carries a stored verdict still counts as
    fresh, and all active states reconcile."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    now = datetime.now(timezone.utc)
    pockets = [
        types.SimpleNamespace(
            id="fresh", physical_table_name="p_fresh", status="fresh",
            population_eligibility="eligible", hit_count=0, ttl_days=14,
            time_saved_ms_total=0, storage_bytes=0, retired_at=None,
            last_access_at=now, last_refresh_at=now, last_match_at=now,
        ),
        types.SimpleNamespace(
            id="parked", physical_table_name="p_parked", status="fresh",
            population_eligibility="ineligible", hit_count=0, ttl_days=14,
            time_saved_ms_total=0, storage_bytes=0, retired_at=None,
            last_access_at=now, last_refresh_at=now, last_match_at=None,
        ),
        types.SimpleNamespace(
            id="stale", physical_table_name="p_stale", status="stale",
            population_eligibility="unknown", hit_count=0, ttl_days=14,
            time_saved_ms_total=0, storage_bytes=0, retired_at=None,
            last_access_at=now, last_refresh_at=now, last_match_at=None,
        ),
    ]

    async def _get(cls, obj_id):
        if cls is Model and str(obj_id) == str(TEST_MODEL_ID):
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)
    calls = {"n": 0}
    route_counts = types.SimpleNamespace(all=lambda: [("source", 1)])
    skip_top = types.SimpleNamespace(first=lambda: None)

    async def _execute(_stmt):
        calls["n"] += 1
        if calls["n"] == 1:
            return _result_with(pockets)
        if calls["n"] == 2:
            return types.SimpleNamespace(scalar_one=lambda: 0)
        if calls["n"] == 3:
            return []
        if calls["n"] == 4:
            return route_counts
        return skip_top

    db.execute = _execute
    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)):
        resp = await client.get(f"{PREFIX}/metrics")

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["total_pockets"] == 3
    assert data["fresh_pockets"] == 2
    assert data["stale_pockets"] == 1
    assert data["ineligible_pockets"] == 0
    assert data["zero_match_fresh_pockets"] == 1
    assert data["fresh_pockets"] + data["stale_pockets"] + data["invalidating_pockets"] + data["failed_pockets"] + data["ineligible_pockets"] == data["total_pockets"]


@pytest.mark.asyncio
async def test_refresh_pocket_returns_202_queued(client):
    """F-005-23: POST /refresh queues the work and returns 202 with a queued
    run, instead of blocking the request on the full CTAS."""
    db = make_mock_db()
    pocket_id = uuid.uuid4()
    scoped_model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    pocket = types.SimpleNamespace(id=pocket_id, model_id=TEST_MODEL_ID)
    now = datetime.now(timezone.utc)

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        if cls is PocketDefinition:
            return pocket
        return None

    db.get = AsyncMock(side_effect=_get)

    def _fake_add(obj):
        obj.id = uuid.uuid4()
        obj.started_at = now
        obj.completed_at = None
        obj.rows_written = None
        obj.bytes_processed = None
        obj.error_message = None

    db.add = MagicMock(side_effect=_fake_add)
    db.refresh = AsyncMock(return_value=None)

    # Do not actually run the background refresh in the unit test.
    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), patch(
        "src.api.pockets._run_pocket_refresh_in_background", new_callable=AsyncMock
    ):
        resp = await client.post(f"{PREFIX}/{pocket_id}/refresh")

    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["status"] == "queued"
    assert body["refresh_mode"] == "manual"
    assert body["triggered_by"] == "api"


# ---------------------------------------------------------------------------
# Refresh policy round-trip (GET -> 404, PUT create, GET, PUT update)
# ---------------------------------------------------------------------------


def _scalar_result(value):
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    return r


@pytest.mark.asyncio
async def test_get_refresh_policy_returns_404_when_not_configured(client):
    db = make_mock_db()
    pocket_id = uuid.uuid4()
    scoped_model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    pocket = types.SimpleNamespace(id=pocket_id, model_id=TEST_MODEL_ID)

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        if cls is PocketDefinition:
            return pocket
        return None

    db.get = AsyncMock(side_effect=_get)
    db.execute = AsyncMock(return_value=_scalar_result(None))

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)):
        resp = await client.get(f"{PREFIX}/{pocket_id}/refresh/policy")

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Refresh policy not configured"


@pytest.mark.asyncio
async def test_upsert_refresh_policy_creates_new_policy_when_absent(client):
    db = make_mock_db()
    pocket_id = uuid.uuid4()
    scoped_model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    pocket = types.SimpleNamespace(
        id=pocket_id, model_id=TEST_MODEL_ID, creation_origin="auto",
        physical_table_name="pocket_test",
    )
    now = datetime.now(timezone.utc)

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        if cls is PocketDefinition:
            return pocket
        return None

    db.get = AsyncMock(side_effect=_get)
    db.execute = AsyncMock(return_value=_scalar_result(None))

    def _fake_add(obj):
        obj.id = uuid.uuid4()
        obj.pocket_definition_id = pocket_id
        obj.created_at = now
        obj.updated_at = now

    db.add = MagicMock(side_effect=_fake_add)

    async def _refresh(obj):
        return None

    db.refresh = AsyncMock(side_effect=_refresh)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)):
        resp = await client.put(
            f"{PREFIX}/{pocket_id}/refresh/policy",
            json={"cron_expression": "0 2 * * *", "is_enabled": True},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["cron_expression"] == "0 2 * * *"
    assert body["is_enabled"] is True
    assert pocket.creation_origin == "manual"
    [record] = audit_records(db)
    assert record.action == "pocket.refresh_policy_update"
    assert record.detail["refresh_policy"]["cron_expression"] == "0 2 * * *"


# ---------------------------------------------------------------------------
# Validate SQL — routes through query-router via _validate_via_router
# ---------------------------------------------------------------------------


@pytest.fixture
def pocket_parser(monkeypatch):
    """Load the existing query-router parser without importing its API app."""
    from pathlib import Path
    import src
    monkeypatch.setattr(src, "__path__", [*src.__path__, str(Path(__file__).resolve().parents[2] / "query-router" / "src")])
    from src.parsing.sql_parser import parse_sql_to_ir
    return parse_sql_to_ir


_PAGINATED_WRAPPERS = [
    "(SELECT * FROM modely) LIMIT 1",
    "(SELECT * FROM modely) FETCH FIRST 1 ROW ONLY",
    "(SELECT * FROM modely) FETCH FIRST ROW ONLY",
    "(SELECT * FROM modely) OFFSET 1",
    "((SELECT * FROM modely) LIMIT 1)",
    "((SELECT * FROM modely) OFFSET 1) LIMIT ALL",
    *[
        "(" * depth + f"SELECT * FROM modely {operator} SELECT * FROM modely {tail}" + ")" * depth
        for operator in ("UNION ALL", "UNION", "INTERSECT", "EXCEPT")
        for depth in (0, 1, 3)
        for tail in ("", "LIMIT 1")
    ],
]


def _parsed_router_response(parser, sql):
    parsed = parser(sql, str(TEST_MODEL_ID))
    return _router_response(**{field: getattr(parsed, field) for field in (
        "select_star", "from_tables", "grain", "has_complex_sql",
        "has_unresolvable_where", "limit", "offset", "has_distinct",
    )})


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", _PAGINATED_WRAPPERS)
@pytest.mark.parametrize("operation", ["validate", "dry-run", "create", "patch"])
async def test_pocket_writers_refuse_paginated_query_wrappers(client, pocket_parser, sql, operation):
    """Bug-11920/11999: every writer uses the real parser's structural verdict."""
    db = make_mock_db()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely")
    pocket = _pocket_response_stub([])
    pocket.id, pocket.model_id = uuid.uuid4(), TEST_MODEL_ID
    pocket.defining_sql, pocket.status = "SELECT * FROM modely", "fresh"
    db.get = AsyncMock(side_effect=lambda cls, _id: {Model: model, PocketDefinition: pocket}.get(cls))

    async def validate(_model_id, statement, _bearer):
        return _parsed_router_response(pocket_parser, statement)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(side_effect=validate)), \
         patch("src.api.pockets._route_query", AsyncMock()) as probe:
        body = {"defining_sql": sql}
        if operation == "create":
            body["target_id"] = str(uuid.uuid4())
            response = await client.post(PREFIX, json=body, headers=AUTH_HEADERS)
        elif operation == "patch":
            response = await client.patch(f"{PREFIX}/{pocket.id}", json=body, headers=AUTH_HEADERS)
        else:
            response = await client.post(f"{PREFIX}/{operation}", json=body, headers=AUTH_HEADERS)

    assert response.status_code == {"create": 400, "patch": 422}.get(operation, 200), response.text
    result = response.json()
    if operation in ("create", "patch"):
        assert "COMPLEX_SQL_NOT_ALLOWED" in {v["code"] for v in result["detail"]["violations"]}
    else:
        assert result["ok"] is False
        assert "subqueries" in result["error"]
    db.commit.assert_not_awaited()
    probe.assert_not_awaited()
    assert pocket.defining_sql == "SELECT * FROM modely" and pocket.status == "fresh"


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", _PAGINATED_WRAPPERS)
async def test_refresh_cannot_publish_a_paginated_query_wrapper(pocket_parser, sql):
    """Bug-11920/11999: stored set operations also fail before materialisation."""
    from shared.pocket import refresh

    payload = _parsed_router_response(pocket_parser, sql)
    # Keep the HTTP and persistence seams isolated; the real parser, structural
    # validator and public refresh failure/publication decision all execute.
    @asynccontextmanager
    async def router_client(*_args, **_kwargs):
        yield types.SimpleNamespace(post=AsyncMock(return_value=types.SimpleNamespace(
            status_code=200, json=lambda: payload,
        )))

    @asynccontextmanager
    async def refresh_lock(*_args, **_kwargs):
        yield

    pocket = PocketDefinition(id=uuid.uuid4(), model_id=TEST_MODEL_ID, target_id=uuid.uuid4(),
        defining_sql=sql, physical_table_name="wrapper", status="stale")
    model = types.SimpleNamespace(id=TEST_MODEL_ID, slug="modely")
    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda cls, _id: {Model: model, PocketDefinition: pocket}.get(cls))
    db.scalar = AsyncMock(return_value=False)
    with patch.object(refresh, "pocket_refresh_lock", refresh_lock), \
         patch.object(refresh.httpx, "AsyncClient", router_client), \
         patch.object(refresh, "_mint_service_token", return_value="test-token"), \
         patch.object(refresh, "_resolve_pocket_refresh_alert", AsyncMock()), \
         patch.object(refresh, "_notify_pocket_refresh_failure", AsyncMock()), \
         patch.object(refresh, "resolve_effective_budget", AsyncMock(return_value=None)), \
         patch.object(refresh, "_refresh_same_db", AsyncMock()) as materialise:
        run = await refresh.refresh_pocket_definition(pocket.id, db, tenant_id=TEST_TENANT)
    assert run.status == "failed" and pocket.status == "failed"
    assert "subqueries" in run.error_message
    db.commit.assert_awaited_once()
    materialise.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "SELECT * FROM modely WHERE country_code = 'GB'",
    "SELECT * FROM modely WHERE country_code = 'GB' LIMIT ALL",
    "SELECT * FROM modely WHERE country_code = 'GB' LIMIT NULL",
    "SELECT * FROM modely WHERE country_code = 'LIMIT'",
    "SELECT * FROM modely WHERE country_code = 'LIMIT ALL' LIMIT NULL",
    'SELECT * FROM modely WHERE "LIMIT" = 1',
])
async def test_validate_pocket_sql_ok(client, sql, pocket_parser):
    """Bug-11440/11836: one parsed probe cap, with unbounded definitions and
    literal/identifier data preserved. Both SQL statements use the real parser."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    async def validate(model_id, statement, _bearer):
        parsed = pocket_parser(statement, str(model_id))
        return _router_response(limit=parsed.limit, filters=[vars(item) for item in parsed.filters])

    async def execute(model_id, statement, _bearer):
        from sqlglot import parse_one, exp
        parsed = pocket_parser(statement, str(model_id))
        assert parsed.limit == 1
        ast = parse_one(statement, read="postgres")
        assert len(list(ast.find_all(exp.Limit))) == 1
        assert ast.args.get("where") == parse_one(sql, read="postgres").args.get("where")
        return {"columns": ["c1"]}

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(side_effect=validate)), \
         patch("src.api.pockets._route_query", AsyncMock(side_effect=execute)) as probe:
        resp = await client.post(
            f"{PREFIX}/validate",
            json={"defining_sql": sql},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["stage"] == "probe"

    probe.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["validate", "dry-run"])
@pytest.mark.parametrize("limit", [0, 3, 1000000])
async def test_validate_and_dry_run_refuse_a_parsed_limit(client, endpoint, limit, pocket_parser):
    """Bug-11678: validate and dry-run give the verdict create/update give; a
    row-limited definition is refused before any probe reads the model."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
    )
    db.get = AsyncMock(side_effect=lambda cls, obj_id: scoped_model if cls is Model else None)

    async def validate(model_id, statement, _bearer):
        parsed = pocket_parser(statement, str(model_id))
        return _router_response(limit=parsed.limit)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(side_effect=validate)), \
         patch("src.api.pockets._route_query", AsyncMock(return_value={"columns": ["c1"], "rows": [[1]]})) as probe:
        resp = await client.post(
            f"{PREFIX}/{endpoint}",
            json={"defining_sql": f"SELECT * FROM modely LIMIT {limit}"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is False
    assert "LIMIT clause" in data["error"]
    probe.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["validate", "dry-run"])
@pytest.mark.parametrize(
    ("sql", "facts", "code", "text"),
    [
        ("SELECT * FROM modely OFFSET 10", {"offset": 10}, "OFFSET_NOT_ALLOWED", "OFFSET clause"),
        ("SELECT DISTINCT * FROM modely", {"has_distinct": True}, "DISTINCT_NOT_ALLOWED", "SELECT DISTINCT"),
    ],
)
async def test_bug_11749_validate_and_dry_run_refuse_offset_and_distinct(
    client, endpoint, sql, facts, code, text,
):
    """Bug-11749: OFFSET or SELECT DISTINCT * would cache an incomplete or
    de-duplicated population served as the full subset; refused like LIMIT."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
    )
    db.get = AsyncMock(side_effect=lambda cls, obj_id: scoped_model if cls is Model else None)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=_router_response(**facts))), \
         patch("src.api.pockets._route_query", AsyncMock(return_value={"columns": ["c1"], "rows": [[1]]})) as probe:
        resp = await client.post(
            f"{PREFIX}/{endpoint}", json={"defining_sql": sql}, headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is False
    assert text in data["error"]
    if endpoint == "validate":
        assert {v["code"] for v in data["violations"]} == {code}
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_pocket_sql_rejects_empty(client):
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)):
        resp = await client.post(
            f"{PREFIX}/validate",
            json={"defining_sql": "   "},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert data["stage"] == "parse"
    assert "empty" in data["error"].lower()


@pytest.mark.asyncio
async def test_validate_pocket_sql_fails_on_garbage(client):
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(side_effect=ValueError("SQL parse error"))):
        resp = await client.post(
            f"{PREFIX}/validate",
            json={"defining_sql": "SELECT FROM WHERE ) )"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert data["stage"] == "parse"


# ---------------------------------------------------------------------------
# Dry run — now routed via _route_query
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dry_run_happy_path_returns_row_count(client):
    # Bug-5898: dry-run now reuses _validate_via_router + subset validation
    # (same as validate/create) before the count probe, so this must mock
    # _validate_via_router like every other pockets test does — otherwise
    # the unmocked call attempts a real HTTP request to the query-router.
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)
    route_result = {"rows": [{"__c": 42}]}

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=_router_response())), \
         patch("src.api.pockets._route_query", AsyncMock(return_value=route_result)), \
         patch("src.api.pockets.system_snapshot_get", MagicMock(return_value=300)):
        resp = await client.post(
            f"{PREFIX}/dry-run",
            json={"defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["row_count"] == 42


@pytest.mark.asyncio
async def test_dry_run_rejects_subset_violating_sql(client):
    """Bug-5898: dry-run must reject SQL that fails _check_pocket_structure
    (e.g. FROM a physical table instead of the model slug) instead of
    wrapping it in a COUNT(*) probe and reporting a misleading success."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(
             return_value=_router_response(from_tables=["demo_data.sales_data"])
         )), \
         patch("src.api.pockets._route_query", AsyncMock(
             side_effect=AssertionError("count probe must not run")
         )):
        resp = await client.post(
            f"{PREFIX}/dry-run",
            json={"defining_sql": "SELECT * FROM demo_data.sales_data"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is False
    assert "row_count" not in data or data["row_count"] is None


@pytest.mark.asyncio
async def test_dry_run_rejects_invalid_target_id(client):
    """Bug-5898: same target_id existence check as validate/create."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None  # DataTarget lookup resolves to nothing

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._route_query", AsyncMock(
             side_effect=AssertionError("count probe must not run")
         )):
        resp = await client.post(
            f"{PREFIX}/dry-run",
            json={
                "defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'",
                "target_id": str(uuid.uuid4()),
            },
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert "invalid target_id" in data["error"].lower()


@pytest.mark.asyncio
async def test_validate_pocket_sql_rejects_physical_table_from(client):
    """A pocket whose FROM is a physical table (instead of the model
    slug) must be rejected via _check_pocket_structure."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(
             return_value=_router_response(from_tables=["demo_data.sales_data"])
         )):
        resp = await client.post(
            f"{PREFIX}/validate",
            json={"defining_sql": "SELECT * FROM demo_data.sales_data"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert data["stage"] == "subset"
    codes = {v["code"] for v in (data.get("violations") or [])}
    assert "FROM_NOT_MODEL" in codes


@pytest.mark.asyncio
async def test_validate_pocket_sql_rejects_invalid_target_id(client):
    """Bug-5898: validate must load and check a supplied target_id the same
    way create does — an unresolvable/foreign target_id must not be
    reported as a validated pocket."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None  # DataTarget lookup resolves to nothing

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)):
        resp = await client.post(
            f"{PREFIX}/validate",
            json={
                "defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'",
                "target_id": str(uuid.uuid4()),
            },
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert "invalid target_id" in data["error"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["absent", "missing", "foreign"])
async def test_unavailable_target_connection_refused_before_pocket_writes(client, reference):
    from shared.db.models import DataTarget, ProjectConnection

    db = make_mock_db()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely")
    target = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=model.id,
        project_connection_id=None if reference == "absent" else uuid.uuid4(),
    )
    rows = {Model: model, DataTarget: target}
    if reference == "foreign":
        rows[ProjectConnection] = types.SimpleNamespace(
            id=target.project_connection_id, project_id=uuid.uuid4(), connection_type="bigquery",
        )
    db.get = AsyncMock(side_effect=lambda cls, obj_id: rows.get(cls))
    body = {
        "target_id": str(target.id),
        "defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'",
    }
    with (
        patch("src.api.pockets.get_tenant_db", async_gen_from(db)),
        patch("src.api.pockets._validate_via_router", AsyncMock(return_value=_router_response())),
        patch("src.api.pockets.system_snapshot_get", return_value=["manual", "schedule"]),
    ):
        for endpoint in ("validate", "dry-run"):
            response = await client.post(f"{PREFIX}/{endpoint}", json=body, headers=AUTH_HEADERS)
            assert response.status_code == 200
            assert response.json()["ok"] is False
            assert response.json()["error"] == "Pocket target connection is unavailable."

        response = await client.post(
            PREFIX, headers=AUTH_HEADERS,
            json={**body, "refresh_policy": "schedule", "refresh_cron": "0 2 * * *", "ttl_days": 14},
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "Pocket target connection is unavailable."
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_pocket_sql_rejects_unsupported_cross_connector_target(client):
    """Bug-5898: validate must run the same source/target connector
    compatibility check create does (via _pocket_combo_error), not just
    confirm the target row exists."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
    )
    target_id = uuid.uuid4()
    target = types.SimpleNamespace(
        id=target_id, model_id=TEST_MODEL_ID, project_connection_id="conn-pg",
    )
    pg_conn = types.SimpleNamespace(
        id="conn-pg", connection_type="postgresql", project_id=TEST_PROJECT_ID,
    )
    unsupported_source = types.SimpleNamespace(id="conn-snowflake", connection_type="snowflake")

    async def _get(cls, obj_id):
        from shared.db.models import DataTarget, ProjectConnection
        if cls is Model:
            return scoped_model
        if cls is DataTarget:
            return target
        if cls is ProjectConnection:
            return pg_conn
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets.resolve_source_connection", AsyncMock(return_value=unsupported_source)), \
         patch("src.api.pockets.is_same_database", return_value=False):
        resp = await client.post(
            f"{PREFIX}/validate",
            json={
                "defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'",
                "target_id": str(target_id),
            },
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert "cross-connector" in data["error"].lower()


@pytest.mark.asyncio
async def test_validate_pocket_sql_accepts_select_from_model_slug(client):
    """Structural check passes when FROM references the model slug."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(
             return_value=_router_response(
                 filters=[{"dimension_name": "base_amount", "operator": "gt", "value": 4950}],
             )
         )), \
         patch("src.api.pockets._route_query", AsyncMock(return_value={"columns": ["c1"]})):
        resp = await client.post(
            f"{PREFIX}/validate",
            json={"defining_sql": "SELECT * FROM modely WHERE base_amount > 4950"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["stage"] == "probe"


# ---------------------------------------------------------------------------
# Bug-8162 — an unreachable validator is not a verdict on the user's SQL.
#
# The sibling of ``scratchpad_measures._validate_expression_against_model``.
# ``_validate_via_router`` already failed CLOSED, but it collapsed "the router
# is down" into the same ValueError as "the router rejected your SQL", so an
# outage surfaced to a modeller as "Pocket SQL failed validation" — telling
# them their correct SQL was wrong. A network error escaped uncaught as a 500.
# ---------------------------------------------------------------------------


def _httpx_client_raising(exc: Exception):
    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            raise exc

    return _Client


def _httpx_client_returning(status: int, payload: dict | None = None):
    class _Resp:
        status_code = status
        text = "stub"

        def json(self):
            return payload if payload is not None else {}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return _Resp()

    return _Client


@pytest.mark.asyncio
async def test_bug_8162_router_5xx_is_unavailability_not_a_rejection(monkeypatch):
    """Bug-8162: a 5xx must raise RouterUnavailableError, not ValueError."""
    import httpx as _httpx

    from src.api import pockets as pk

    monkeypatch.setattr(pk.httpx, "AsyncClient", _httpx_client_returning(503))
    with pytest.raises(pk.RouterUnavailableError):
        await pk._validate_via_router(TEST_MODEL_ID, "SELECT * FROM modely WHERE country_code = 'GB'", "tok")

    # A network error is the same class of "no answer".
    monkeypatch.setattr(
        pk.httpx, "AsyncClient", _httpx_client_raising(_httpx.ConnectError("down"))
    )
    with pytest.raises(pk.RouterUnavailableError):
        await pk._validate_via_router(TEST_MODEL_ID, "SELECT * FROM modely WHERE country_code = 'GB'", "tok")

    # ...and a 4xx is still a verdict, still a ValueError. RouterUnavailableError
    # deliberately does not subclass ValueError, so the two never blur.
    monkeypatch.setattr(
        pk.httpx,
        "AsyncClient",
        _httpx_client_returning(400, {"detail": "unknown column"}),
    )
    with pytest.raises(ValueError) as exc:
        await pk._validate_via_router(TEST_MODEL_ID, "SELECT * FROM modely WHERE country_code = 'GB'", "tok")
    assert not isinstance(exc.value, pk.RouterUnavailableError)
    assert "unknown column" in str(exc.value)


@pytest.mark.asyncio
async def test_bug_11570_router_without_limit_field_is_unavailability(monkeypatch):
    """Bug-11570: an older router omits ``limit``; that is not "no LIMIT"."""
    from src.api import pockets as pk

    legacy = _router_response()
    del legacy["limit"]
    monkeypatch.setattr(pk.httpx, "AsyncClient", _httpx_client_returning(200, legacy))
    with pytest.raises(pk.RouterUnavailableError):
        await pk._validate_via_router(TEST_MODEL_ID, "SELECT * FROM modely LIMIT 100", "tok")

    current = _router_response(limit=None)
    monkeypatch.setattr(pk.httpx, "AsyncClient", _httpx_client_returning(200, current))
    assert await pk._validate_via_router(TEST_MODEL_ID, "SELECT * FROM modely", "tok") == current


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["offset", "has_distinct"])
async def test_bug_11749_router_without_offset_or_distinct_is_unavailability(monkeypatch, field):
    """Bug-11749: an older router that omits ``offset`` or ``has_distinct``
    gives no verdict on those rules; that is not "no OFFSET" or "no DISTINCT"."""
    from src.api import pockets as pk

    legacy = _router_response()
    del legacy[field]
    monkeypatch.setattr(pk.httpx, "AsyncClient", _httpx_client_returning(200, legacy))
    with pytest.raises(pk.RouterUnavailableError):
        await pk._validate_via_router(TEST_MODEL_ID, "SELECT * FROM modely", "tok")


@pytest.mark.asyncio
async def test_bug_8162_create_pocket_503s_when_router_unavailable(client):
    """Bug-8162 END-TO-END: an outage answers 503 and persists nothing.

    The SQL below is valid. Before the fix the caller got a 400 saying their
    SQL failed validation — a false statement about correct SQL, and the exact
    "careless implementation" the decision warned against.
    """
    from src.api.pockets import RouterUnavailableError

    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
        seed="deadbeef",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(
             side_effect=RouterUnavailableError("router returned HTTP 503")
         )):
        resp = await client.post(
            PREFIX,
            json={
                "target_id": str(uuid.uuid4()),
                "defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'",
                "refresh_policy": "manual",
                "ttl_days": 14,
            },
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 503, resp.text
    detail = resp.json()["detail"]
    assert "validator_unavailable" in detail
    assert "not been rejected" in detail
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_bug_8162_validate_endpoint_503s_instead_of_claiming_ok_false(client):
    """Bug-8162: ``ok=false, stage="parse"`` is a verdict; an outage has none."""
    from src.api.pockets import RouterUnavailableError

    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(
             side_effect=RouterUnavailableError("ConnectError: router down")
         )):
        resp = await client.post(
            f"{PREFIX}/validate",
            json={"defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 503, resp.text
    assert "validator_unavailable" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_bug_11753_non_json_200_validate_answers_503(client, monkeypatch):
    """Bug-11753: a proxy page sent with HTTP 200 is no verdict on the SQL; the
    validate endpoint answers 503 (retry), never ``ok=false`` invalid SQL."""
    from src.api import pockets as pk

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return pk.httpx.Response(200, text="<html>gateway maintenance</html>")

    monkeypatch.setattr(pk.httpx, "AsyncClient", _Client)
    with pytest.raises(pk.RouterUnavailableError):
        await pk._validate_via_router(TEST_MODEL_ID, "SELECT * FROM modely", "tok")

    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
    )
    db.get = AsyncMock(side_effect=lambda cls, obj_id: scoped_model if cls is Model else None)
    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)):
        resp = await client.post(
            f"{PREFIX}/validate",
            json={"defining_sql": "SELECT * FROM modely"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 503, resp.text
    assert "validator_unavailable" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_bug_8162_real_rejection_still_reads_as_a_verdict(client):
    """Bug-8162 (other half): a genuine 4xx rejection must NOT say "retry".

    Fail-closed is only half the decision — the response must still tell a user
    with genuinely bad SQL that their SQL is bad. This pins the contrast, so an
    implementation that answers 503 to everything cannot pass.
    """
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
        seed="deadbeef",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(
             side_effect=ValueError("column no_such_col does not exist")
         )):
        resp = await client.post(
            PREFIX,
            json={
                "target_id": str(uuid.uuid4()),
                "defining_sql": "SELECT no_such_col FROM modely",
                "refresh_policy": "manual",
                "ttl_days": 14,
            },
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert "no_such_col" in detail
    assert "validator_unavailable" not in detail
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_create_pocket_rejects_sql_outside_model(client):
    """POST .../pockets must reject a defining_sql that reads from a
    physical table instead of the model slug (HTTP 400)."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
        seed="deadbeef",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(
             return_value=_router_response(from_tables=["demo_data.sales_data"])
         )):
        resp = await client.post(
            PREFIX,
            json={
                "target_id": str(uuid.uuid4()),
                "defining_sql": "SELECT * FROM demo_data.sales_data",
                "refresh_policy": "manual",
                "ttl_days": 14,
            },
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 400
    detail = resp.json()["detail"]
    codes = {v["code"] for v in detail["violations"]}
    assert "FROM_NOT_MODEL" in codes


@pytest.mark.asyncio
async def test_validate_pocket_sql_rejects_unresolvable_where_fail_closed(client):
    """F-005-01: has_unresolvable_where must FAIL CLOSED at validate — the
    stored predicates would under-describe the cached rows, so the pocket is
    non-routable and must be refused, not merely warned about."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(
             return_value=_router_response(has_unresolvable_where=True)
         )), \
         patch("src.api.pockets._route_query", AsyncMock(return_value={"columns": ["c1"]})):
        resp = await client.post(
            f"{PREFIX}/validate",
            json={"defining_sql": 'SELECT * FROM modely WHERE channel_code = "WEB"'},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is False
    assert data["stage"] == "subset"
    codes = {v["code"] for v in (data.get("violations") or [])}
    assert "UNRESOLVABLE_WHERE" in codes


@pytest.mark.asyncio
async def test_create_pocket_rejects_unresolvable_where_fail_closed(client):
    """F-005-01: POST .../pockets must reject (HTTP 400) a defining_sql whose
    WHERE the engine cannot fully extract — no under-describing predicate set
    is ever persisted."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
        seed="deadbeef",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(
             return_value=_router_response(has_unresolvable_where=True)
         )):
        resp = await client.post(
            PREFIX,
            json={
                "target_id": str(uuid.uuid4()),
                "defining_sql": 'SELECT * FROM modely WHERE channel_code = "WEB"',
                "refresh_policy": "manual",
                "ttl_days": 14,
            },
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    codes = {v["code"] for v in detail["violations"]}
    assert "UNRESOLVABLE_WHERE" in codes
    # The pocket row must never be flushed/committed.
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_patch_pocket_rejects_unresolvable_where_fail_closed(client):
    """F-005-01: PATCH with a new defining_sql whose WHERE cannot be fully
    extracted must fail closed (HTTP 422) rather than weaken the stored
    predicate set the matcher trusts."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
    )
    pocket_id = uuid.uuid4()
    existing_pocket = PocketDefinition(
        model_id=TEST_MODEL_ID,
        target_id=uuid.uuid4(),
        physical_table_name="pocket_x",
        defining_sql="SELECT * FROM modely WHERE country = 'GB'",
        query_fingerprint="fp",
        predicate_set_hash="h",
        refresh_policy="manual",
        ttl_days=14,
        status="failed",
    )
    existing_pocket.id = pocket_id

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        if cls is PocketDefinition:
            return existing_pocket
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(
             return_value=_router_response(has_unresolvable_where=True)
         )):
        resp = await client.patch(
            f"{PREFIX}/{pocket_id}",
            json={"defining_sql": 'SELECT * FROM modely WHERE channel_code = "WEB"'},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    codes = {v["code"] for v in detail["violations"]}
    assert "UNRESOLVABLE_WHERE" in codes
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_patch_pocket_rejects_unknown_refresh_policy(client):
    """Bug-6108 / Bug-6593: PATCH must reject an unknown refresh_policy, not
    write it. A token outside the policy universe ({schedule, manual, event})
    is refused at the schema boundary (Pydantic 422) — the same status create
    returns for the same malformed input, so the two endpoints stay consistent.
    The handler's per-tenant allow-list (400) is a distinct rule for a
    universe-valid token a tenant has disabled; it is not exercised here."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
        display_name="Model Y",
    )
    pocket_id = uuid.uuid4()
    existing = PocketDefinition(
        model_id=TEST_MODEL_ID, target_id=uuid.uuid4(),
        physical_table_name="pocket_x", defining_sql="SELECT * FROM modely WHERE country_code = 'GB'",
        query_fingerprint="fp", predicate_set_hash="h",
        refresh_policy="manual", ttl_days=14, status="stale",
    )
    existing.id = pocket_id

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        if cls is PocketDefinition:
            return existing
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets.system_snapshot_get", MagicMock(
             side_effect=lambda key, **kw: ["manual", "schedule"] if "allowed" in key else 14
         )):
        resp = await client.patch(
            f"{PREFIX}/{pocket_id}",
            json={"refresh_policy": "every_hour"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 422, resp.text
    assert "refresh_policy must be one of" in resp.text
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_patch_pocket_rejects_invalid_cron(client):
    """Bug-6108 / Bug-6593: PATCH must reject an unparseable refresh_cron instead
    of silently writing a cron the scheduler can never fire. The cron is
    validated at the schema boundary (Pydantic 422), matching create for the
    same malformed input; the handler cron check is defense-in-depth behind it."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
        display_name="Model Y",
    )
    pocket_id = uuid.uuid4()
    existing = PocketDefinition(
        model_id=TEST_MODEL_ID, target_id=uuid.uuid4(),
        physical_table_name="pocket_x", defining_sql="SELECT * FROM modely WHERE country_code = 'GB'",
        query_fingerprint="fp", predicate_set_hash="h",
        refresh_policy="schedule", ttl_days=14, status="stale",
    )
    existing.id = pocket_id

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        if cls is PocketDefinition:
            return existing
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets.system_snapshot_get", MagicMock(
             side_effect=lambda key, **kw: ["manual", "schedule"] if "allowed" in key else 14
         )):
        resp = await client.patch(
            f"{PREFIX}/{pocket_id}",
            json={"refresh_cron": "not a cron"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 422, resp.text
    assert "Invalid cron expression" in resp.text
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_patch_pocket_schedule_change_syncs_policy_row(client):
    """Bug-6108: a PATCH that sets a scheduled refresh must upsert the
    authoritative PocketRefreshPolicy child row (the scheduler reads it), not
    just the deprecated pocket.refresh_cron column."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
        display_name="Model Y",
    )
    pocket_id = uuid.uuid4()
    existing = PocketDefinition(
        model_id=TEST_MODEL_ID, target_id=uuid.uuid4(),
        physical_table_name="pocket_x", defining_sql="SELECT * FROM modely WHERE country_code = 'GB'",
        query_fingerprint="fp", predicate_set_hash="h",
        refresh_policy="manual", ttl_days=14, status="stale",
    )
    existing.id = pocket_id

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        if cls is PocketDefinition:
            return existing
        return None

    db.get = AsyncMock(side_effect=_get)

    def _execute(*args, **kwargs):
        result = MagicMock()
        # No pre-existing policy row -> the sync inserts one.
        result.scalar_one_or_none.return_value = None
        # Final select echoes a valid response object.
        result.scalar_one.return_value = _pocket_response_stub([])
        return result

    db.execute = AsyncMock(side_effect=_execute)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets.system_snapshot_get", MagicMock(
             side_effect=lambda key, **kw: ["manual", "schedule"] if "allowed" in key else 14
         )):
        resp = await client.patch(
            f"{PREFIX}/{pocket_id}",
            json={"refresh_policy": "schedule", "refresh_cron": "0 3 * * *"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200, resp.text
    policies = [
        call.args[0]
        for call in db.add.call_args_list
        if call.args and isinstance(call.args[0], PocketRefreshPolicy)
    ]
    assert len(policies) == 1, "scheduled PATCH must upsert the refresh-policy row"
    assert policies[0].cron_expression == "0 3 * * *"
    assert policies[0].is_enabled is True


# ---------------------------------------------------------------------------
# Bug-1093 / Bug-1096 (F-005): predicate rows are derived authoritatively from
# the validated SQL at every defining_sql write. The matcher trusts these rows
# to decide routability, so they must describe the cached slice exactly — never
# a client-supplied claim that under-describes (over-claims coverage of) it.
# ---------------------------------------------------------------------------


def _captured_predicates(db) -> list:
    """Return every PocketPredicate instance passed to db.add (in order)."""
    from shared.db.models import PocketPredicate

    out = []
    for call in db.add.call_args_list:
        obj = call.args[0] if call.args else None
        if isinstance(obj, PocketPredicate):
            out.append(obj)
    return out


def _pocket_response_stub(predicate_rows):
    """A minimally-valid PocketDefinitionResponse source object that echoes the
    predicate rows the producer actually persisted, so the route's final select
    validates while the test asserts the real persisted predicate set."""
    now = datetime.now(timezone.utc)
    preds = [
        types.SimpleNamespace(
            id=uuid.uuid4(),
            pocket_definition_id=uuid.uuid4(),
            column_name=p.column_name,
            operator=p.operator,
            value_json=p.value_json,
            created_at=now,
        )
        for p in predicate_rows
    ]
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        created_by=None,
        target_id=uuid.uuid4(),
        target_schema="public",
        physical_table_name="pocket_x",
        row_count=0,
        defining_sql="SELECT * FROM modely WHERE x = 1",
        query_fingerprint="fp",
        predicate_set_hash="h",
        refresh_policy="manual",
        refresh_cron=None,
        incremental_column=None,
        incremental_lookback_hours=None,
        ttl_days=14,
        storage_bytes=0,
        status="stale",
        failure_reason=None,
        last_refresh_at=None,
        last_access_at=None,
        last_match_at=None,
        hit_count=0,
        time_saved_ms_total=0,
        created_at=now,
        updated_at=now,
        retired_at=None,
        predicates=preds,
        refresh_policy_row=None,
    )


@pytest.mark.asyncio
async def test_compound_edit_is_one_locked_atomic_route_write(client):
    """L13-F6: production compound route owns one lock and one commit.

    The response query is kept at the route boundary, so this proves the
    definition and policy are accepted through the shipped endpoint together,
    rather than only asserting a mocked hook call.
    """
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    pocket = PocketDefinition(
        model_id=TEST_MODEL_ID,
        target_id=uuid.uuid4(),
        physical_table_name="pocket_x",
        defining_sql="SELECT 1",
        query_fingerprint="old",
        predicate_set_hash="old-hash",
        refresh_policy="schedule",
        ttl_days=14,
        status="stale",
    )
    pocket.id = uuid.uuid4()
    policy = PocketRefreshPolicy(
        pocket_definition_id=pocket.id,
        cron_expression="0 2 * * *",
        is_enabled=False,
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        if cls is PocketDefinition:
            return pocket
        return None

    db.get = AsyncMock(side_effect=_get)
    response_result = MagicMock()
    response_result.scalar_one.return_value = _pocket_response_stub([])
    policy_result = MagicMock()
    policy_result.scalar_one_or_none.return_value = policy
    db.execute = AsyncMock(side_effect=[MagicMock(), policy_result, response_result])
    events: list[str] = []
    lock = AsyncMock(side_effect=lambda *_a, **_k: events.append("lock"))
    count = AsyncMock(side_effect=lambda *_a, **_k: events.append("count"))
    router_response = _router_response(query_fingerprint="new-fingerprint")

    with (
        patch("src.api.pockets.get_tenant_db", async_gen_from(db)),
        patch("src.api.pockets.acquire_model_definition_lock", lock),
        patch("src.api.pockets.refuse_pocket_over_row_limit", count),
        patch("src.api.pockets._validate_via_router", AsyncMock(return_value=router_response)),
    ):
        resp = await client.post(
            f"{PREFIX}/{pocket.id}/compound-edit",
            json={
                "definition": {"defining_sql": "SELECT 2"},
                "policy": {"cron_expression": "0 3 * * *", "is_enabled": True},
            },
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200, resp.text
    lock.assert_awaited_once_with(db, TEST_MODEL_ID)
    # Bug-13306: the source row count runs before the model lock is taken.
    assert events == ["count", "lock"]
    db.commit.assert_awaited_once()
    assert pocket.defining_sql == "SELECT 2"
    assert policy.cron_expression == "0 3 * * *"
    assert policy.is_enabled is True


@pytest.mark.asyncio
async def test_l13_r2_f7_compound_edit_enforces_canonical_invariants(client):
    """Compound history writes must share PATCH structure/policy/conflict gates."""

    async def run_case(*, router_response=None, policy_values=None, flush_error=None, body):
        db = make_mock_db()
        scoped_model = types.SimpleNamespace(
            id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
        )
        pocket = PocketDefinition(
            model_id=TEST_MODEL_ID, target_id=uuid.uuid4(),
            physical_table_name="pocket_x", defining_sql="SELECT * FROM modely WHERE country_code = 'GB'",
            query_fingerprint="old", predicate_set_hash="old-hash",
            refresh_policy="manual", ttl_days=14, status="stale",
        )
        pocket.id = uuid.uuid4()
        policy = PocketRefreshPolicy(
            pocket_definition_id=pocket.id,
            cron_expression="0 2 * * *", is_enabled=False,
        )

        async def _get(cls, obj_id):
            if cls is Model:
                return scoped_model
            if cls is PocketDefinition:
                return pocket
            return None

        db.get = AsyncMock(side_effect=_get)
        policy_result = MagicMock()
        policy_result.scalar_one_or_none.return_value = policy
        db.execute = AsyncMock(side_effect=[MagicMock(), policy_result])
        db.flush = AsyncMock(side_effect=flush_error)
        db.rollback = AsyncMock()
        with (
            patch("src.api.pockets.get_tenant_db", async_gen_from(db)),
            patch("src.api.pockets.acquire_model_definition_lock", new=AsyncMock()),
            patch("src.api.pockets._validate_via_router", AsyncMock(return_value=router_response)),
            patch("src.api.pockets.system_snapshot_get", MagicMock(return_value=policy_values or ["manual", "schedule", "event"])),
        ):
            response = await client.post(
                f"{PREFIX}/{pocket.id}/compound-edit",
                json=body,
                headers=AUTH_HEADERS,
            )
        return response, db

    invalid_structure, invalid_db = await run_case(
        router_response=_router_response(from_tables=["demo_data.sales_data"]),
        body={
            "definition": {"defining_sql": "SELECT * FROM demo_data.sales_data"},
            "policy": {"cron_expression": None, "is_enabled": False},
        },
    )
    assert invalid_structure.status_code == 422
    assert "FROM_NOT_MODEL" in invalid_structure.text
    invalid_db.commit.assert_not_awaited()
    assert not any(
        call.args and isinstance(call.args[0], PocketPredicate)
        for call in invalid_db.add.call_args_list
    )

    tenant_policy, tenant_db = await run_case(
        policy_values=["manual", "schedule"],
        body={
            "definition": {"refresh_policy": "event"},
            "policy": {"cron_expression": None, "is_enabled": False},
        },
    )
    assert tenant_policy.status_code == 400
    assert "refresh_policy must be one of" in tenant_policy.text
    tenant_db.commit.assert_not_awaited()

    duplicate, duplicate_db = await run_case(
        router_response=_router_response(query_fingerprint="duplicate-shape"),
        flush_error=IntegrityError("duplicate", {}, Exception("duplicate")),
        body={
            "definition": {"defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'"},
            "policy": {"cron_expression": None, "is_enabled": False},
        },
    )
    # The session reports the duplicate identity when it flushes the edit,
    # before the audit record is written.
    assert duplicate.status_code == 409
    assert "same query shape" in duplicate.text
    duplicate_db.commit.assert_not_awaited()
    duplicate_db.rollback.assert_awaited_once()
    assert audit_records(duplicate_db) == []


@pytest.mark.asyncio
async def test_create_pocket_rejects_unsupported_source_connector(client):
    """Bug-5475: a pocket whose source connector differs from its target
    connector (e.g. BigQuery source -> PostgreSQL target) is rejected at
    creation (HTTP 400) with a clear message — never persisted to fail or hang
    on refresh."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
        display_name="Model Y", seed="deadbeef",
    )
    target_id = uuid.uuid4()
    target = types.SimpleNamespace(
        id=target_id, model_id=TEST_MODEL_ID, project_connection_id="conn-pg",
    )
    pg_conn = types.SimpleNamespace(
        id="conn-pg", connection_type="postgresql", project_id=TEST_PROJECT_ID,
    )
    unsupported_source = types.SimpleNamespace(id="conn-snowflake", connection_type="snowflake")

    async def _get(cls, obj_id):
        from shared.db.models import DataTarget, ProjectConnection
        if cls is Model:
            return scoped_model
        if cls is DataTarget:
            return target
        if cls is ProjectConnection:
            return pg_conn
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=_router_response())), \
         patch("src.api.pockets.resolve_source_connection", AsyncMock(return_value=unsupported_source)), \
         patch("src.api.pockets.is_same_database", return_value=False), \
         patch("src.api.pockets.system_snapshot_get", MagicMock(side_effect=lambda key, **kw: ["manual"] if "allowed" in key else 14)):
        resp = await client.post(
            PREFIX,
            json={
                "target_id": str(target_id),
                "defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'",
                "refresh_policy": "manual",
                "ttl_days": 14,
            },
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 400, resp.text
    assert "Cross-connector pocket materialisation is not supported" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_pocket_allows_bigquery_same_connector_target(client):
    """Bug-5475: a BigQuery source + BigQuery target (same connection) is now a
    supported pocket combination and must persist (HTTP 201)."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
        display_name="Model Y", seed="deadbeef",
    )
    target_id = uuid.uuid4()
    target = types.SimpleNamespace(
        id=target_id, model_id=TEST_MODEL_ID, project_connection_id="conn-bq",
    )
    bq_conn = types.SimpleNamespace(
        id="conn-bq", connection_type="bigquery", project_id=TEST_PROJECT_ID,
    )

    async def _get(cls, obj_id):
        from shared.db.models import DataTarget, ProjectConnection
        if cls is Model:
            return scoped_model
        if cls is DataTarget:
            return target
        if cls is ProjectConnection:
            return bq_conn
        return None

    db.get = AsyncMock(side_effect=_get)

    def _execute(*args, **kwargs):
        result = MagicMock()
        result.scalar_one.return_value = _pocket_response_stub([])
        return result

    db.execute = AsyncMock(side_effect=_execute)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=_router_response())), \
         patch("src.api.pockets.resolve_source_connection", AsyncMock(return_value=bq_conn)), \
         patch("src.api.pockets.is_same_database", return_value=True), \
         patch("src.api.pockets.system_snapshot_get", MagicMock(side_effect=lambda key, **kw: ["manual"] if "allowed" in key else 14)):
        resp = await client.post(
            PREFIX,
            json={
                "target_id": str(target_id),
                "defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'",
                "refresh_policy": "manual",
                "ttl_days": 14,
            },
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 201, resp.text
    db.commit.assert_called()
    created = [call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], PocketDefinition)]
    assert len(created) == 1
    assert created[0].created_by == uuid.UUID(int=77)


def _configure_owned_target(db, model, monkeypatch):
    from shared.db.models import DataTarget, ProjectConnection

    conn = types.SimpleNamespace(
        id=uuid.uuid4(), project_id=model.project_id, connection_type="postgresql",
    )
    target = types.SimpleNamespace(
        id=uuid.uuid4(), model_id=model.id, project_connection_id=conn.id,
    )
    rows = {Model: model, DataTarget: target, ProjectConnection: conn}

    async def _get(cls, obj_id):
        row = rows.get(cls)
        return row if row and row.id == obj_id else None

    db.get = AsyncMock(side_effect=_get)
    monkeypatch.setattr("src.api.pockets.resolve_source_connection", AsyncMock(return_value=conn))
    return target.id


@pytest.mark.asyncio
async def test_create_scheduled_pocket_creates_refresh_policy_row(client, monkeypatch):
    """Bug-5575: refresh_policy='schedule' must create the enabled
    PocketRefreshPolicy row the scheduler sweep joins on."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
        seed="deadbeef",
    )
    target_id = _configure_owned_target(db, scoped_model, monkeypatch)

    def _execute(*args, **kwargs):
        result = MagicMock()
        result.scalar_one.return_value = _pocket_response_stub(_captured_predicates(db))
        return result

    db.execute = AsyncMock(side_effect=_execute)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=_router_response())), \
         patch("src.api.pockets.system_snapshot_get", MagicMock(side_effect=lambda key, **kw: ["manual", "schedule"] if "allowed" in key else 14)):
        resp = await client.post(
            PREFIX,
            json={
                "target_id": str(target_id),
                "defining_sql": "SELECT * FROM modely WHERE country_code = 'GB'",
                "refresh_policy": "schedule",
                "refresh_cron": "0 2 * * *",
                "ttl_days": 14,
            },
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 201, resp.text
    policies = [
        call.args[0]
        for call in db.add.call_args_list
        if call.args and isinstance(call.args[0], PocketRefreshPolicy)
    ]
    assert len(policies) == 1
    assert policies[0].cron_expression == "0 2 * * *"
    assert policies[0].is_enabled is True


@pytest.mark.asyncio
@pytest.mark.parametrize("country_code", ["AE", "LIMIT"])
@pytest.mark.parametrize("limit", [None, 0, 3])
async def test_create_pocket_ignores_weaker_client_predicates(client, monkeypatch, country_code, limit):
    """Bug-11440 preserves literal data and Bug-6995 refuses real clauses.

    Bug-1096 (F-005): a create whose client `predicates` payload is WEAKER
    than the actual SQL filters must persist the SQL-derived predicates, never
    the client claim. The router extracts two filters (country_code='AE' AND
    an escaped customer_segment pattern); the client sends only [country_code=AE]. The
    persisted predicate rows must reflect BOTH SQL filters."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
        seed="deadbeef",
    )
    target_id = _configure_owned_target(db, scoped_model, monkeypatch)

    # Final select after commit echoes the persisted predicate rows.
    def _execute(*args, **kwargs):
        result = MagicMock()
        result.scalar_one.return_value = _pocket_response_stub(_captured_predicates(db))
        return result

    db.execute = AsyncMock(side_effect=_execute)

    router_resp = _router_response(
        from_tables=["modely"],
        limit=limit,
        query_fingerprint="fp-ae-retail",
        filters=[
            {"dimension_name": "country_code", "operator": "eq", "value": country_code},
            {"dimension_name": "customer_segment", "operator": "like", "pattern": "RETAIL!_%", "like_escape": "!"},
        ],
    )

    limit_sql = "" if limit is None else f" LIMIT {limit}"
    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=router_resp)), \
         patch("src.api.pockets.system_snapshot_get", MagicMock(side_effect=lambda key, **kw: ["manual"] if "allowed" in key else 14)):
        resp = await client.post(
            PREFIX,
            json={
                "target_id": str(target_id),
                "defining_sql": f"SELECT * FROM modely WHERE country_code = '{country_code}' AND customer_segment LIKE 'RETAIL!_%' ESCAPE '!'{limit_sql}",
                "refresh_policy": "manual",
                "ttl_days": 14,
                # Deliberately WEAKER than the SQL: omits customer_segment.
                "predicates": [{"column_name": "country_code", "operator": "eq", "value": country_code}],
            },
            headers=AUTH_HEADERS,
        )

    if limit is not None:
        assert resp.status_code == 400, resp.text
        codes = {v["code"] for v in resp.json()["detail"]["violations"]}
        assert codes == {"LIMIT_NOT_ALLOWED"}
        db.commit.assert_not_called()
        assert _captured_predicates(db) == []
        return
    assert resp.status_code == 201, resp.text
    db.commit.assert_called()
    persisted = _captured_predicates(db)
    cols = {p.column_name for p in persisted}
    # The SQL had TWO filters; the client claimed ONE. Persisted set must be
    # the SQL set — never the weaker client claim.
    assert cols == {"country_code", "customer_segment"}, cols
    assert len(persisted) == 2
    seg = next(p for p in persisted if p.column_name == "customer_segment")
    assert seg.value_json == {"pattern": "RETAIL!_%", "like_escape": "!"}

    country = next(p for p in persisted if p.column_name == "country_code")
    assert country.value_json == {"value": country_code}


@pytest.mark.asyncio
async def test_patch_pocket_narrowing_sql_rebuilds_predicate_rows(client):
    """Bug-1093 (F-005): a PATCH that narrows defining_sql must delete the old
    predicate rows and reinsert rows derived from the NEW validated SQL. The
    existing pocket holds [country_code=AE]; the PATCH narrows it to
    country_code='AE' AND an escaped customer_segment pattern. The producer must (a) issue
    a DELETE of the old predicate rows and (b) add a PocketPredicate for BOTH
    new filters."""
    from sqlalchemy.sql.dml import Delete

    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
    )
    pocket_id = uuid.uuid4()
    existing_pocket = PocketDefinition(
        model_id=TEST_MODEL_ID,
        target_id=uuid.uuid4(),
        physical_table_name="pocket_x",
        defining_sql="SELECT * FROM modely WHERE country_code = 'AE'",
        query_fingerprint="fp-old",
        predicate_set_hash="h-old",
        refresh_policy="manual",
        ttl_days=14,
        status="fresh",
    )
    existing_pocket.id = pocket_id

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        if cls is PocketDefinition:
            return existing_pocket
        return None

    db.get = AsyncMock(side_effect=_get)

    delete_statements = []

    def _execute(*args, **kwargs):
        stmt = args[0] if args else None
        if isinstance(stmt, Delete):
            delete_statements.append(stmt)
        result = MagicMock()
        result.scalar_one.return_value = _pocket_response_stub(_captured_predicates(db))
        return result

    db.execute = AsyncMock(side_effect=_execute)

    router_resp = _router_response(
        from_tables=["modely"],
        query_fingerprint="fp-ae-retail",
        filters=[
            {"dimension_name": "country_code", "operator": "eq", "value": "AE"},
            {"dimension_name": "customer_segment", "operator": "like", "pattern": "RETAIL!_%", "like_escape": "!"},
        ],
    )

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=router_resp)):
        resp = await client.patch(
            f"{PREFIX}/{pocket_id}",
            json={"defining_sql": "SELECT * FROM modely WHERE country_code = 'AE' AND customer_segment LIKE 'RETAIL!_%' ESCAPE '!'"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 200, resp.text
    db.commit.assert_called()
    # Old predicate rows must be deleted.
    assert len(delete_statements) == 1, "narrowing PATCH must DELETE old predicate rows"
    # New predicate rows must reflect the NEW SQL's two filters.
    persisted = _captured_predicates(db)
    cols = {p.column_name for p in persisted}
    assert cols == {"country_code", "customer_segment"}, cols
    assert len(persisted) == 2
    segment = next(p for p in persisted if p.column_name == "customer_segment")
    assert segment.value_json == {"pattern": "RETAIL!_%", "like_escape": "!"}
    assert existing_pocket.status == "stale"


@pytest.mark.asyncio
async def test_patch_pocket_refuses_limit_clause(client):
    """Bug-11607: a definition edit may not add a LIMIT the create path refuses."""
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely", display_name="Model Y",
    )
    pocket_id = uuid.uuid4()
    existing_pocket = PocketDefinition(
        model_id=TEST_MODEL_ID,
        target_id=uuid.uuid4(),
        physical_table_name="pocket_x",
        defining_sql="SELECT * FROM modely",
        query_fingerprint="fp-old",
        predicate_set_hash="h-old",
        refresh_policy="manual",
        ttl_days=14,
        status="fresh",
    )
    existing_pocket.id = pocket_id

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        if cls is PocketDefinition:
            return existing_pocket
        return None

    db.get = AsyncMock(side_effect=_get)
    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=_router_response(limit=100))):
        resp = await client.patch(
            f"{PREFIX}/{pocket_id}",
            json={"defining_sql": "SELECT * FROM modely LIMIT 100"},
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 422, resp.text
    codes = {v["code"] for v in resp.json()["detail"]["violations"]}
    assert codes == {"LIMIT_NOT_ALLOWED"}
    db.commit.assert_not_called()
    assert existing_pocket.defining_sql == "SELECT * FROM modely"
    assert existing_pocket.status == "fresh"


@pytest.mark.asyncio
@pytest.mark.parametrize("flush_errors, expected, message", [
    ([IntegrityError("stmt", {}, Exception("uq collision"))], 409, "same query shape"),
    (
        [IntegrityError("stmt", {}, Exception('null value in column "ttl_days" violates not-null constraint'))],
        422, "required pocket field",
    ),
    ([None, RuntimeError("audit store unavailable")], None, None),
])
async def test_patch_pocket_constraint_failures_keep_their_client_errors(
    client, flush_errors, expected, message,
):
    """F-005-02 (residual), Bug-8909, Bug-13781: a PATCH whose new defining_sql
    recomputes an identity that collides with another pocket on this model's
    partial unique index surfaces a 409 (like create), and a required field set
    to null a 422, not a raw 500. The session reports the constraint when it
    flushes the edit, before the audit record is written: the edit is rolled
    back and no audit record or commit follows. A failure to write the audit
    record itself fails the edit, uncommitted."""
    from shared.audit.logger import AuditWriteError

    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
    )
    pocket_id = uuid.uuid4()
    existing_pocket = PocketDefinition(
        model_id=TEST_MODEL_ID,
        target_id=uuid.uuid4(),
        physical_table_name="pocket_x",
        defining_sql="SELECT * FROM modely WHERE country_code = 'AE'",
        query_fingerprint="fp-old",
        predicate_set_hash="h-old",
        refresh_policy="manual",
        ttl_days=14,
        status="fresh",
    )
    existing_pocket.id = pocket_id

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        if cls is PocketDefinition:
            return existing_pocket
        return None

    db.get = AsyncMock(side_effect=_get)
    db.flush = AsyncMock(side_effect=flush_errors)
    db.rollback = AsyncMock()

    router_resp = _router_response(
        query_fingerprint="fp-collide",
        filters=[{"dimension_name": "country_code", "operator": "eq", "value": "SA"}],
    )

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=router_resp)):
        request = client.patch(
            f"{PREFIX}/{pocket_id}",
            json={"defining_sql": "SELECT * FROM modely WHERE country_code = 'SA'"},
            headers=AUTH_HEADERS,
        )
        if expected is None:
            with pytest.raises(AuditWriteError):
                await request
        else:
            resp = await request

    db.commit.assert_not_awaited()
    if expected is not None:
        assert resp.status_code == expected, resp.text
        assert message in resp.text
        db.rollback.assert_awaited_once()
        assert audit_records(db) == []


@pytest.mark.asyncio
async def test_dry_run_requires_authentication(client):
    # Bug-5898: dry-run now validates via _validate_via_router before the
    # count probe (_route_query) — mock that to succeed so the auth
    # failure this test targets is exercised on the probe itself, same as
    # the other pockets tests mock _validate_via_router.
    db = make_mock_db()
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely",
    )

    async def _get(cls, obj_id):
        if cls is Model:
            return scoped_model
        return None

    db.get = AsyncMock(side_effect=_get)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=_router_response())), \
         patch("src.api.pockets._route_query", AsyncMock(
             side_effect=Exception("401 Unauthorized: authentication required")
         )), \
         patch("src.api.pockets.system_snapshot_get", MagicMock(return_value=300)):
        resp = await client.post(
            f"{PREFIX}/dry-run",
            json={"defining_sql": "SELECT 1 FROM modely"},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert "authentication" in data["error"].lower()


@pytest.mark.asyncio
async def test_create_scheduled_pocket_honours_policy_enabled_flag(client, monkeypatch):
    """Bug-7007: the COMPLETE initial refresh policy is created atomically in the
    single create request. A create carrying refresh_policy_enabled=False must
    write a DISABLED PocketRefreshPolicy row — proving no second setPolicy
    request is needed to finish configuring the pocket."""
    from scripts.seed_demo_pockets_multimodel import POCKETS, creation_body

    spec, = POCKETS["modely"]
    db = make_mock_db()
    pocket_id = uuid.uuid4()

    async def assign_identity():
        for call in db.add.call_args_list:
            if isinstance(call.args[0], PocketDefinition):
                call.args[0].id = pocket_id

    db.flush.side_effect = assign_identity
    scoped_model = types.SimpleNamespace(
        id=TEST_MODEL_ID,
        project_id=TEST_PROJECT_ID,
        slug="modely",
        display_name="Model Y",
        seed="deadbeef",
    )
    target_id = _configure_owned_target(db, scoped_model, monkeypatch)
    owned = db.get.side_effect

    async def _get(cls, obj_id):
        if cls is PocketDefinition and obj_id == pocket_id:
            return next(c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], PocketDefinition))
        return await owned(cls, obj_id)

    db.get = AsyncMock(side_effect=_get)

    def _execute(*args, **kwargs):
        result = MagicMock()
        result.scalar_one.return_value = _pocket_response_stub(_captured_predicates(db))
        return result

    db.execute = AsyncMock(side_effect=_execute)

    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)), \
         patch("src.api.pockets._validate_via_router", AsyncMock(return_value=_router_response())), \
         patch("src.api.pockets.system_snapshot_get", MagicMock(side_effect=lambda key, **kw: ["manual", "schedule"] if "allowed" in key else 14)):
        resp = await client.post(
            PREFIX,
            json=creation_body(spec, str(target_id)),
            headers=AUTH_HEADERS,
        )

    assert resp.status_code == 201, resp.text
    policies = [
        call.args[0]
        for call in db.add.call_args_list
        if call.args and isinstance(call.args[0], PocketRefreshPolicy)
    ]
    # Exactly one policy row, created in the same transaction, honouring the
    # caller's disabled state — no separate PUT /refresh/policy required.
    assert len(policies) == 1
    assert policies[0].cron_expression == "0 2 * * *"
    assert policies[0].is_enabled is False
    policy = policies[0]
    assert policy.pocket_definition_id == pocket_id
    policy.id = uuid.uuid4()
    policy.created_at = policy.updated_at = datetime.now(timezone.utc)
    db.execute = AsyncMock(return_value=_scalar_result(policy))
    with patch("src.api.pockets.get_tenant_db", async_gen_from(db)):
        saved = await client.get(f"{PREFIX}/{pocket_id}/refresh/policy", headers=AUTH_HEADERS)
    assert saved.status_code == 200, saved.text
    assert saved.json()["cron_expression"] == spec["refresh_policy"]["cron_expression"]
    assert saved.json()["is_enabled"] is False


# ---------------------------------------------------------------------------
# Bug-8581 — deleting a pocket must not leave the query-router serving it.
# ---------------------------------------------------------------------------


def _pocket_row():
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        physical_table_name="pocket_abc",
        target_schema="public",
        target_id=uuid.uuid4(),
        status="fresh",
        retired_at=None,
    )


class _RollbackExpiredPocket:
    """Raise like an expired async ORM attribute after rollback."""

    def __init__(self):
        self._id = uuid.uuid4()
        self.model_id = TEST_MODEL_ID
        self.physical_table_name = "pocket_abc"
        self.target_schema = "public"
        self.target_id = uuid.uuid4()
        self.status = "fresh"
        self.retired_at = None
        self.expired = False

    @property
    def id(self):
        if self.expired:
            raise InvalidRequestError(
                "greenlet_spawn has not been called; expired pocket.id"
            )
        return self._id


@asynccontextmanager
async def _noop_pocket_delete_lock(*_args, **_kwargs):
    """Keep API unit tests independent of PostgreSQL advisory-lock plumbing."""
    yield


@pytest.mark.asyncio
async def test_bug_8581_delete_pocket_evicts_the_query_router_cache(client):
    """Observed live (LIVE-POCKET-RLS-001): after a pocket DELETE returned 204
    and its physical table was verified gone, the same query kept returning
    route_type=pocket with the deleted pocket's id and a routed SQL naming the
    dropped table, for 15+ seconds — replayed from the router's result cache.

    Mechanism 2 of the cache-invalidation contract (mechanism 1, the serve-time
    servability check, lives in the query-router): clear the receiving replica
    immediately, so the operator who just deleted a pocket does not keep being
    told it is serving. Deleting the wired call fails this test."""
    from src.api import pockets as _pockets

    pocket = _pocket_row()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    db = make_mock_db()
    db.get = AsyncMock(return_value=pocket)

    evict = AsyncMock()
    with (
        patch("src.api.pockets.get_tenant_db", async_gen_from(db)),
        patch.object(_pockets, "ensure_model_in_project", new=AsyncMock(return_value=model)),
        patch.object(_pockets, "drop_pocket_storage", new=AsyncMock()),
        patch.object(_pockets, "pocket_refresh_lock", new=_noop_pocket_delete_lock),
        patch.object(_pockets, "_evict_query_router_cache", evict),
    ):
        resp = await client.delete(f"{PREFIX}/{pocket.id}", headers=AUTH_HEADERS)

    assert resp.status_code == 204, resp.text
    evict.assert_awaited_once_with(TEST_MODEL_ID, TEST_TENANT)
    assert [r.action for r in audit_records(db)] == ["pocket.delete"]


@pytest.mark.asyncio
async def test_bug_8581_delete_still_succeeds_when_the_router_is_unreachable(client):
    """Best-effort by contract, exercised through the REAL helper: the delete has
    already committed, so an unreachable query-router must not turn a completed
    delete into an error. Uses the real ``_evict_query_router_cache`` with a
    broken transport rather than a raising mock — a mock that raises would be
    asserting a shape the helper cannot produce. The serve-time servability check
    in the query-router is what makes correctness independent of this call
    landing at all."""
    import httpx as _httpx
    from src.api import pockets as _pockets

    pocket = _pocket_row()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    db = make_mock_db()
    db.get = AsyncMock(return_value=pocket)

    class _BrokenClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def delete(self, *a, **k):
            raise _httpx.ConnectError("query-router unreachable")

    with (
        patch("src.api.pockets.get_tenant_db", async_gen_from(db)),
        patch.object(_pockets, "ensure_model_in_project", new=AsyncMock(return_value=model)),
        patch.object(_pockets, "drop_pocket_storage", new=AsyncMock()),
        patch.object(_pockets, "pocket_refresh_lock", new=_noop_pocket_delete_lock),
        patch("httpx.AsyncClient", _BrokenClient),
    ):
        resp = await client.delete(f"{PREFIX}/{pocket.id}", headers=AUTH_HEADERS)

    assert resp.status_code == 204, resp.text
    assert db.delete.await_count == 1


@pytest.mark.asyncio
async def test_bug9430_delete_returns_retryable_conflict_when_refresh_is_in_flight(client):
    """Delete must not race a live pocket CTAS/streaming refresh."""
    from shared.pocket_refresh_lock import PocketRefreshInFlightError
    from src.api import pockets as _pockets

    pocket = _pocket_row()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    db = make_mock_db()
    db.get = AsyncMock(return_value=pocket)

    @asynccontextmanager
    async def _conflict(*_args, **_kwargs):
        raise PocketRefreshInFlightError(pocket.id)
        yield  # pragma: no cover

    with (
        patch("src.api.pockets.get_tenant_db", async_gen_from(db)),
        patch.object(_pockets, "ensure_model_in_project", new=AsyncMock(return_value=model)),
        patch.object(_pockets, "pocket_refresh_lock", new=_conflict),
        patch.object(_pockets, "drop_pocket_storage", new=AsyncMock()),
    ):
        resp = await client.delete(f"{PREFIX}/{pocket.id}", headers=AUTH_HEADERS)

    assert resp.status_code == 409, resp.text
    assert "in flight" in resp.json()["detail"]
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_bug8579_delete_surfaces_storage_failure_and_retains_metadata(client):
    """A failed physical drop is evidence of incomplete cleanup, not 204."""
    from src.api import pockets as _pockets

    pocket = _pocket_row()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    db = make_mock_db()
    db.get = AsyncMock(return_value=pocket)

    with (
        patch("src.api.pockets.get_tenant_db", async_gen_from(db)),
        patch.object(_pockets, "ensure_model_in_project", new=AsyncMock(return_value=model)),
        patch.object(_pockets, "pocket_refresh_lock", new=_noop_pocket_delete_lock),
        patch.object(
            _pockets,
            "drop_pocket_storage",
            new=AsyncMock(side_effect=RuntimeError("target unavailable")),
        ),
    ):
        resp = await client.delete(f"{PREFIX}/{pocket.id}", headers=AUTH_HEADERS)

    assert resp.status_code == 503, resp.text
    assert "not deleted" in resp.json()["detail"]
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_bug8579_delete_does_not_read_expired_pocket_after_rollback(client):
    """Rollback expiration cannot turn the retained-metadata 503 into a 500."""
    from src.api import pockets as _pockets

    pocket = _RollbackExpiredPocket()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID)
    db = make_mock_db()
    db.get = AsyncMock(return_value=pocket)
    original_rollback = db.rollback

    async def _rollback_and_expire():
        pocket.expired = True
        await original_rollback()

    db.rollback = AsyncMock(side_effect=_rollback_and_expire)

    with (
        patch("src.api.pockets.get_tenant_db", async_gen_from(db)),
        patch.object(_pockets, "ensure_model_in_project", new=AsyncMock(return_value=model)),
        patch.object(_pockets, "pocket_refresh_lock", new=_noop_pocket_delete_lock),
        patch.object(
            _pockets,
            "drop_pocket_storage",
            new=AsyncMock(side_effect=RuntimeError("target unavailable")),
        ),
    ):
        resp = await client.delete(
            f"{PREFIX}/{pocket._id}", headers=AUTH_HEADERS,
        )

    assert resp.status_code == 503, resp.text
    assert "not deleted" in resp.json()["detail"]
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["group", "sql", "clear_group"])
async def test_partial_definition_edit_validates_effective_group_and_invalidates_build(edit):
    """Bug-13031: SQL-only and group-only edits use one context and stale the old build."""
    from src.api import pockets
    from shared.schemas.domains.aggregates_security import PocketDefinitionUpdate

    old, new = uuid.uuid4(), uuid.uuid4()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely")
    pocket = types.SimpleNamespace(fact_group_id=old, defining_sql="SELECT * FROM modely",
                                   incremental_column=None, created_by=None)
    values = {"group": {"fact_group_id": new}, "sql": {"defining_sql": "SELECT * FROM modely WHERE country = 'GB'"},
              "clear_group": {"fact_group_id": None}}[edit]
    db = make_mock_db()
    validator = AsyncMock(return_value=_router_response())
    with patch.object(pockets, "_validate_via_router", validator), patch.object(
        pockets, "ensure_ref_in_model", AsyncMock()
    ):
        updates, predicates = await pockets._prepare_pocket_definition_update(
            db, model=model, pocket=pocket, body=PocketDefinitionUpdate(**values),
            current_user=types.SimpleNamespace(raw_token="token", tenant_id="acme"))
    expected_group = None if edit == "clear_group" else new if edit == "group" else old
    expected_sql = values.get("defining_sql", pocket.defining_sql)
    validator.assert_awaited_once()
    args, kwargs = validator.await_args
    assert args[:2] == (TEST_MODEL_ID, expected_sql)
    assert _token_claims(args[2])["pocket_creator_id"] is None
    assert kwargs == ({"fact_group_id": expected_group} if expected_group is not None else {})
    assert updates["status"] == "stale"
    assert updates["row_manifest"] is None and updates["active_refresh_run_id"] is None
    assert updates["built_for_version_id"] is None
    assert predicates is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["", "/validate", "/dry-run"])
async def test_pocket_authored_group_is_scoped_before_any_router_probe(client, path):
    """Bug-13031: an unknown and a foreign body group share the owner's refusal."""
    from fastapi import HTTPException
    from src.api import pockets
    db = make_mock_db()
    model = types.SimpleNamespace(id=TEST_MODEL_ID, project_id=TEST_PROJECT_ID, slug="modely")
    group_id = uuid.uuid4()
    scope = AsyncMock(side_effect=HTTPException(422, "fact_group_id is not in this model"))
    validator = AsyncMock()
    with patch.object(pockets, "get_tenant_db", async_gen_from(db)), patch.object(
        pockets, "ensure_model_in_project", AsyncMock(return_value=model)
    ), patch.object(pockets, "ensure_ref_in_model", scope), patch.object(pockets, "_validate_via_router", validator):
        response = await client.post(PREFIX + path, json={"fact_group_id": str(group_id),
            "defining_sql": "SELECT * FROM modely", "target_id": str(uuid.uuid4())}, headers=AUTH_HEADERS)
    assert response.status_code == 422
    assert scope.await_args.kwargs["ref_id"] == group_id
    assert scope.await_args.kwargs["model_id"] == TEST_MODEL_ID
    assert scope.await_args.kwargs["project_id"] == TEST_PROJECT_ID
    validator.assert_not_called()
    db.add.assert_not_called()
