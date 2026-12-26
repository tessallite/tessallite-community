"""API tests for the Named Query authoring routes (model-service).

Key behaviours:
  - create validates through the router + derives output_columns/shape (201)
  - validation failure, DML, @ references and column-cap overages are 400s
  - the @ namespace is shared with parameters and named sets (409)
  - patch re-validates draft changes while preserving the published artifact
  - delete cascades + evicts the router cache
  - refresh queues a background run (202); policy upsert
"""
from __future__ import annotations

import types
import uuid
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from src.api.named_queries import _validate_via_router as _real_validate_via_router

from .conftest import (
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    NOW,
    make_mock_db,
    make_model,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/named-queries"

_VALID_OK = {"ok": True, "errors": [], "dimension_types": {"branch_id": "text"}}
_VALID_FAIL = {"ok": False, "errors": ["Unknown column: bogus_col"]}


class _Scalars:
    """The ScalarResult half returned by ``Result.scalars()``.

    Kept distinct from the Result so the fake honours the real SQLAlchemy
    contract the Bug-8924 guard pins (a fake must not return itself from
    ``scalars()``, which silently collapses Result and ScalarResult).
    """

    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return list(self._items)

    def first(self):
        return self._items[0] if self._items else None

    def one_or_none(self):
        return self._items[0] if self._items else None


class _ScalarResult:
    def __init__(self, items):
        self._items = list(items)

    def scalars(self):
        return _Scalars(self._items)

    def all(self):
        return list(self._items)

    def first(self):
        return self._items[0] if self._items else None

    def scalar_one_or_none(self):
        return self._items[0] if self._items else None

    def scalar_one(self):
        return self._items[0]

    def one_or_none(self):
        return self._items[0] if self._items else None


_EMPTY = _ScalarResult([])


def _make_nq_response_obj(nq_id: uuid.UUID, *, artifact=None, policy=None):
    return types.SimpleNamespace(
        id=nq_id,
        model_id=TEST_MODEL_ID,
        name="TopCities",
        display_name=None,
        description=None,
        display_folder=None,
        definition_sql='SELECT * FROM "test-model" WHERE branch_id = \'1\'',
        output_columns=[{"name": "*", "type": "string"}],
        shape="projection",
        row_cap=None,
        column_cap=None,
        certification_status="draft",
        created_by="test@example.com",
        artifact=artifact,
        refresh_policy_row=policy,
        created_at=NOW,
        updated_at=NOW,
    )


def _make_artifact_obj(*, status="stale"):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        target_id=uuid.uuid4(),
        physical_table_name="nq_abc123_abcd",
        target_schema="public",
        row_count=None,
        status=status,
        failure_reason=None,
        last_refresh_at=None,
        retired_at=None,
        row_manifest=None,
    )


def _make_execute_script(*results):
    """Statement-agnostic script: yields each result in order, then empty."""
    iterator = iter(list(results))

    async def _side(*_a, **_kw):
        try:
            return next(iterator)
        except StopIteration:
            return _EMPTY

    return AsyncMock(side_effect=_side)


def _make_db(*, nq_obj=None):
    """A mock session with: get side-effect (model / named query), add that
    assigns ids (so response validation sees a real UUID), and an execute
    script."""
    db = make_mock_db()
    added: list = []

    def _add(obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        added.append(obj)

    db.add = MagicMock(side_effect=_add)

    async def _refresh(obj):
        # Server defaults are filled by the DB on flush + refresh; the mock
        # session refreshes nothing, so stamp the missing timestamps here.
        for field in ("started_at", "created_at", "updated_at"):
            if hasattr(obj, field) and getattr(obj, field, None) is None:
                setattr(obj, field, NOW)

    db.refresh = AsyncMock(side_effect=_refresh)

    async def _get(cls, pk):
        if cls.__name__ == "Model":
            return make_model()
        if cls.__name__ == "NamedQuery":
            return nq_obj if nq_obj is not None else _make_nq_response_obj(pk)
        return None

    db.get = AsyncMock(side_effect=_get)
    db.execute = _make_execute_script()
    return db


@pytest.fixture(autouse=True)
def _patch_router_validation():
    with (
        patch(
            "src.api.named_queries._validate_via_router",
            new=AsyncMock(return_value=_VALID_OK),
        ),
        patch(
            "src.api.named_queries.system_snapshot_get",
            new=MagicMock(return_value=200),
        ),
        patch(
            "src.api.named_queries._evict_query_router_cache",
            new=AsyncMock(),
        ),
    ):
        yield


def _auth_headers(role: str = "admin") -> dict:
    return {"Authorization": f"Bearer test-token-{role}"}


def _patch_tenant_db(monkeypatch, db):
    from .conftest import async_gen_from

    monkeypatch.setattr(
        "src.api.named_queries.get_tenant_db", async_gen_from(db)
    )


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

async def test_create_named_query_success(client, monkeypatch) -> None:
    reload_obj = _make_nq_response_obj(uuid.uuid4())
    db = _make_db()
    # model-lock, 3 namespace checks (empty), then the post-commit reload.
    db.execute = _make_execute_script(
        _EMPTY, _EMPTY, _EMPTY, _EMPTY, _ScalarResult([reload_obj])
    )
    _patch_tenant_db(monkeypatch, db)

    payload = {
        "name": "TopCities",
        "definition_sql": 'SELECT * FROM "test-model" WHERE branch_id = \'1\'',
    }
    resp = await client.post(PREFIX, json=payload, headers=_auth_headers())
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["name"] == "TopCities"
    assert body["shape"] == "projection"
    assert body["artifact"] is None


@pytest.mark.parametrize("name", ["", "@", "@@Board", " Revenue", "Revenue "])
async def test_create_and_rename_refuse_unusable_query_names(client, name):
    create = await client.post(
        PREFIX, json={"name": name, "definition_sql": "SELECT * FROM sales"}, headers=_auth_headers(),
    )
    rename = await client.patch(
        f"{PREFIX}/{uuid.uuid4()}", json={"name": name}, headers=_auth_headers(),
    )
    for response in (create, rename):
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"][-1] == "name"


async def test_create_validation_failure_400(client, monkeypatch) -> None:
    db = _make_db()
    _patch_tenant_db(monkeypatch, db)
    with patch(
        "src.api.named_queries._validate_via_router",
        new=AsyncMock(return_value=_VALID_FAIL),
    ):
        resp = await client.post(
            PREFIX,
            json={"name": "Bad", "definition_sql": 'SELECT bogus_col FROM "test-model"'},
            headers=_auth_headers(),
        )
    assert resp.status_code == 400
    assert "validation" in resp.json()["detail"]["message"].lower()


async def test_create_dml_definition_rejected(client, monkeypatch) -> None:
    db = _make_db()
    _patch_tenant_db(monkeypatch, db)
    resp = await client.post(
        PREFIX,
        json={"name": "Bad", "definition_sql": 'DELETE FROM "test-model"'},
        headers=_auth_headers(),
    )
    assert resp.status_code == 400
    assert "read-only SELECT" in resp.json()["detail"]["errors"][0]


async def test_create_at_reference_in_definition_rejected(client, monkeypatch) -> None:
    db = _make_db()
    _patch_tenant_db(monkeypatch, db)
    resp = await client.post(
        PREFIX,
        json={"name": "Bad", "definition_sql": "SELECT * FROM @other"},
        headers=_auth_headers(),
    )
    assert resp.status_code == 400
    assert "@ placeholders" in resp.json()["detail"]["errors"][0]


async def test_create_name_collision_with_parameter_409(client, monkeypatch) -> None:
    db = _make_db()
    param_row = _ScalarResult([(uuid.uuid4(), "@TopCities")])
    # model-lock then the parameter namespace check returns the row.
    db.execute = _make_execute_script(_EMPTY, param_row)
    _patch_tenant_db(monkeypatch, db)
    resp = await client.post(
        PREFIX,
        json={"name": "TopCities", "definition_sql": 'SELECT * FROM "test-model"'},
        headers=_auth_headers(),
    )
    assert resp.status_code == 409
    assert "model parameter" in resp.json()["detail"]


async def test_create_name_collision_with_named_set_409(client, monkeypatch) -> None:
    db = _make_db()
    ns_row = _ScalarResult([(uuid.uuid4(), "TopCities")])
    # model-lock, empty parameter check, then the named-set check hits.
    db.execute = _make_execute_script(_EMPTY, _EMPTY, ns_row)
    _patch_tenant_db(monkeypatch, db)
    resp = await client.post(
        PREFIX,
        json={"name": "TopCities", "definition_sql": 'SELECT * FROM "test-model"'},
        headers=_auth_headers(),
    )
    assert resp.status_code == 409
    assert "named set" in resp.json()["detail"]


async def test_create_column_cap_rejected(client, monkeypatch) -> None:
    db = _make_db()
    _patch_tenant_db(monkeypatch, db)
    with patch(
        "src.api.named_queries.system_snapshot_get",
        new=MagicMock(return_value=2),
    ):
        resp = await client.post(
            PREFIX,
            json={
                "name": "Wide",
                "definition_sql": 'SELECT a, b, c FROM "test-model"',
            },
            headers=_auth_headers(),
        )
    assert resp.status_code == 400
    assert "max_columns" in resp.json()["detail"]["errors"][0]


# ---------------------------------------------------------------------------
# Patch / delete / policy / runs
# ---------------------------------------------------------------------------

async def test_draft_edit_keeps_the_published_artifact_and_can_clear_caps(client, monkeypatch) -> None:
    """Bug-14206, Bug-14733."""
    artifact = _make_artifact_obj(status="fresh")
    nq_obj = _make_nq_response_obj(uuid.uuid4(), artifact=artifact)
    nq_obj.row_cap = 100
    nq_obj.column_cap = 5
    db = _make_db(nq_obj=nq_obj)
    # 1st execute = the model-definition lock; 2nd = the NQ lookup; 3rd = the
    # post-commit reload.
    db.execute = _make_execute_script(
        _EMPTY, _ScalarResult([nq_obj]), _ScalarResult([nq_obj])
    )
    _patch_tenant_db(monkeypatch, db)
    resp = await client.patch(
        f"{PREFIX}/{nq_obj.id}",
        json={
            "definition_sql": 'SELECT * FROM "test-model" WHERE branch_id = \'2\'',
            "row_cap": None, "column_cap": None,
        },
        headers=_auth_headers(),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["definition_sql"].endswith("= '2'")
    assert resp.json()["artifact"]["status"] == artifact.status == "fresh"
    assert resp.json()["row_cap"] is nq_obj.row_cap is None
    assert resp.json()["column_cap"] is nq_obj.column_cap is None


async def test_viewer_reads_only_published_named_queries_admitted_by_the_router(client, monkeypatch, override_auth):
    from fastapi import HTTPException
    from shared.security import persona_resolver
    from src.api import named_queries as mod
    from shared.db.models import Model, ModelVersion

    model = make_model()
    model.deployed_version_id = uuid.uuid4()
    admitted_id, hidden_id, draft_id = [str(uuid.uuid4()) for _ in range(3)]
    version = types.SimpleNamespace(
        model_id=model.id, created_at=NOW + timedelta(hours=1),
        snapshot_json={"exported_at": NOW.isoformat(), "named_queries": [
            {"id": admitted_id, "name": "RevenueByRegion", "display_name": "Published revenue",
             "definition_sql": "SELECT city FROM sales"},
            {"id": hidden_id, "name": "CostByDepartment", "definition_sql": "SELECT cost FROM sales"},
        ]},
    )
    db = _make_db()

    async def get_metadata(cls, _key):
        return {Model: model, ModelVersion: version}[cls]

    db.get = AsyncMock(side_effect=get_metadata)
    _patch_tenant_db(monkeypatch, db)
    monkeypatch.setattr("src.auth.rbac.effective_binding_role", AsyncMock(return_value="viewer"))
    monkeypatch.setattr(mod, "system_snapshot_get", lambda _key: 15.0)
    override_auth.role = "viewer"
    sales, finance = (types.SimpleNamespace(id=uuid.uuid4()) for _ in range(2))
    monkeypatch.setattr(persona_resolver, "get_assigned_personas", AsyncMock(return_value=[sales, finance]))

    async def catalogue(url, *, params, headers):
        request = httpx.Request("GET", url, params=params, headers=headers)
        try:
            selected = await persona_resolver.resolve_effective_persona(
                db, current_user=override_auth, model_id=model.id,
                requested_persona_id=request.url.params.get("persona_id"),
            )
        except HTTPException as exc:
            return httpx.Response(exc.status_code, request=request, json={"detail": exc.detail})
        row = version.snapshot_json["named_queries"][0 if selected is sales else 1]
        return httpx.Response(200, request=request, json={
            "model_id": str(model.id), "deployed_version_id": str(model.deployed_version_id),
            "named_queries": [{
                "id": row["id"], "name": row["name"], "sql_usable": True, "shape": "projection",
                "output_columns": [{"name": "city", "type": "string"}],
            }],
        })

    to_router = AsyncMock(side_effect=catalogue)
    transport = MagicMock()
    transport.__aenter__.return_value.get = to_router
    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **_kwargs: transport)

    headers = _auth_headers("viewer")
    scope = {
        "persona_id": str(sales.id), "fact_group_id": str(uuid.uuid4()),
        "expected_deployed_version_id": str(model.deployed_version_id),
        "model_persona": ["first:sales", "second:orders"], "model_fact_group": ["first:regions"],
    }
    for url in (PREFIX, f"{PREFIX}/{admitted_id}"):
        for refused in ({}, {"persona_id": str(uuid.uuid4())}):
            assert (await client.get(url, headers=headers, params=refused)).status_code == 403
        stale = {**scope, "expected_deployed_version_id": str(uuid.uuid4())}
        assert (await client.get(url, headers=headers, params=stale)).status_code == 409

    listed = await client.get(PREFIX, headers=headers, params=scope)
    assert listed.status_code == 200, listed.text
    assert [entry["id"] for entry in listed.json()] == [admitted_id]
    item = listed.json()[0]
    assert datetime.fromisoformat(item["created_at"]) == NOW
    assert item["updated_at"] == item["created_at"]
    assert item["display_name"] == "Published revenue"
    assert item["output_columns"] == [{"name": "city", "type": "string"}]
    assert item["definition_sql"] == ""
    assert item["artifact"] is None
    assert item["name"] == "RevenueByRegion"
    assert (await client.get(f"{PREFIX}/{admitted_id}", headers=headers, params=scope)).json() == item
    for unavailable in (hidden_id, draft_id):
        assert (await client.get(f"{PREFIX}/{unavailable}", headers=headers, params=scope)).status_code == 404
    for operational_path in ("analytics", "refresh/runs", "refresh/policy"):
        response = await client.get(f"{PREFIX}/{admitted_id}/{operational_path}", headers=headers)
        assert response.status_code == 403
    assert to_router.call_args.kwargs["params"] == {**scope, "include_named_sets": "false"}
    assert to_router.call_args.kwargs["headers"] == headers

    selected = {"persona_id": str(finance.id)}
    costs = await client.get(PREFIX, headers=headers, params=selected)
    assert [row["name"] for row in costs.json()] == ["CostByDepartment"]
    detail = await client.get(f"{PREFIX}/{hidden_id}", headers=headers, params=selected)
    assert detail.json() == costs.json()[0]
    assert (await client.get(f"{PREFIX}/{admitted_id}", headers=headers, params=selected)).status_code == 404

    monkeypatch.setattr("src.auth.rbac.effective_binding_role", AsyncMock(return_value="modeler"))
    draft = _make_nq_response_obj(uuid.UUID(draft_id))
    db.execute = _make_execute_script(_ScalarResult([draft]), _ScalarResult([draft]))
    drafts = await client.get(PREFIX, headers=headers)
    assert [row["definition_sql"] for row in drafts.json()] == [draft.definition_sql]
    assert (await client.get(f"{PREFIX}/{draft_id}", headers=headers)).json() == drafts.json()[0]
    assert (await client.get(PREFIX, headers=headers, params=scope)).json() == [item]

    monkeypatch.setattr("src.auth.rbac.effective_binding_role", AsyncMock(return_value="viewer"))
    version.snapshot_json = {"named_queries": "unreadable"}
    for url in (PREFIX, f"{PREFIX}/{admitted_id}"):
        refused = await client.get(url, headers=headers)
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "DEPLOYED_SNAPSHOT_INVALID"


async def test_delete_named_query_204(client, monkeypatch) -> None:
    db = _make_db()
    # 1st execute = the NQ lookup; 2nd = the model-definition lock.
    db.execute = _make_execute_script(
        _ScalarResult([_make_nq_response_obj(uuid.uuid4())]), _EMPTY
    )
    _patch_tenant_db(monkeypatch, db)
    resp = await client.delete(f"{PREFIX}/{uuid.uuid4()}", headers=_auth_headers())
    assert resp.status_code == 204


async def test_refresh_queues_background_run(client, monkeypatch) -> None:
    db = _make_db()
    _patch_tenant_db(monkeypatch, db)
    with patch(
        "src.api.named_queries._run_named_query_refresh_in_background",
        new=MagicMock(),
    ):
        resp = await client.post(
            f"{PREFIX}/{uuid.uuid4()}/refresh", headers=_auth_headers()
        )
    assert resp.status_code == 202
    assert resp.json()["status"] == "queued"


@pytest.mark.parametrize("status", ["invalidating", "fresh"])
async def test_bug9193_background_refresh_failure_locks_fallback_writes(monkeypatch, status) -> None:
    """The crash fallback cannot dirty a run/artifact outside the model lock."""
    from shared.db.models import NamedQuery, NamedQueryArtifact, NamedQueryRefreshRun
    from src.api import named_queries as _named_queries

    model_id = TEST_MODEL_ID
    named_query_id = uuid.uuid4()
    run_id = uuid.uuid4()
    nq = _make_nq_response_obj(named_query_id)
    nq.model_id = model_id
    run = types.SimpleNamespace(
        id=run_id,
        named_query_id=named_query_id,
        status="queued",
        error_message=None,
        completed_at=None,
    )
    artifact = _make_artifact_obj(status=status)
    artifact.source_update_epoch = None
    db = _make_db(nq_obj=nq)

    async def _get(cls, object_id):
        if cls is NamedQueryRefreshRun:
            return run
        if cls is NamedQuery:
            return nq
        if cls is NamedQueryArtifact:
            return artifact
        return None

    db.get = AsyncMock(side_effect=_get)
    db.execute = _make_execute_script(_ScalarResult([artifact]))
    lock = AsyncMock()
    _patch_tenant_db(monkeypatch, db)
    monkeypatch.setattr(_named_queries, "acquire_model_definition_lock", lock)

    with patch(
        "shared.named_query.refresh.refresh_named_query_artifact",
        new=AsyncMock(side_effect=RuntimeError("build failed")),
    ):
        await _named_queries._run_named_query_refresh_in_background(
            "tenant-1", named_query_id, run_id, None,
        )

    lock.assert_awaited_once_with(db, model_id)
    assert run.status == "failed"
    assert artifact.status == ("fresh" if status == "fresh" else "failed")
    assert artifact.failure_reason == "build failed"
    db.rollback.assert_awaited_once()
    assert db.commit.await_count == 1


async def test_upsert_refresh_policy(client, monkeypatch) -> None:
    db = _make_db()
    # model-lock, then the policy SELECT (empty -> create).
    db.execute = _make_execute_script(_EMPTY, _EMPTY)
    _patch_tenant_db(monkeypatch, db)
    resp = await client.put(
        f"{PREFIX}/{uuid.uuid4()}/refresh/policy",
        json={"cron_expression": "0 * * * *", "is_enabled": True},
        headers=_auth_headers(),
    )
    assert resp.status_code == 200
    assert resp.json()["is_enabled"] is True

@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [True, False])
async def test_named_query_validation_forwards_scope_and_consumes_owner_verdict(monkeypatch, allowed):
    import json
    import httpx
    from src.api import named_queries
    monkeypatch.setattr(named_queries, "_validate_via_router", _real_validate_via_router)
    scope = {"fact_group_id": str(uuid.uuid4()), "model_fact_groups": {"operand": str(uuid.uuid4())},
        "model_personas": {"operand": str(uuid.uuid4())}, "_field_surface": {"private": "not transport"}}
    persona_id = str(uuid.uuid4())
    requests = []
    def owner(request):
        requests.append(request)
        return httpx.Response(200, json={
            "ok": allowed,
            "errors": [] if allowed else ["Requested group cannot cover this query"],
            "requested_measures": ["revenue"],
        })
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(owner), **kw))
    answer = await named_queries._run_definition_validation(TEST_MODEL_ID,
        'SELECT revenue AS total FROM sales', "current-bearer", query_scope=scope, persona_id=persona_id)
    assert answer.is_valid is allowed
    if allowed:
        assert [column.model_dump() for column in answer.output_columns] == [
            {"name": "total", "type": "number"},
        ]
    else:
        assert answer.errors == ["Requested group cannot cover this query"]
        assert answer.output_columns == []
    request = requests[0]
    assert request.url.path.endswith("/validate") and request.headers["authorization"] == "Bearer current-bearer"
    body = json.loads(request.content)
    assert body["persona_id"] == persona_id
    assert body["fact_group_id"] == scope["fact_group_id"]
    assert body["model_fact_groups"] == scope["model_fact_groups"]
    assert body["model_personas"] == scope["model_personas"]
    assert "_field_surface" not in body


async def test_update_persists_validated_named_query_name(client, monkeypatch):
    from src.api import named_queries as mod
    nq = _make_nq_response_obj(uuid.uuid4())
    db = _make_db(nq_obj=nq)
    db.execute = _make_execute_script(_EMPTY, _ScalarResult([nq]), _ScalarResult([nq]))
    _patch_tenant_db(monkeypatch, db)
    check = AsyncMock()
    monkeypatch.setattr(mod, "_check_at_namespace_collision", check)
    response = await client.patch(f"{PREFIX}/{nq.id}", json={"name": "RenamedCities"}, headers=_auth_headers())
    assert response.status_code == 200, response.text
    assert nq.name == response.json()["name"] == "RenamedCities"
    check.assert_awaited_once_with(db, TEST_MODEL_ID, "RenamedCities", exclude_named_query_id=nq.id)
    db.commit.assert_awaited_once()
