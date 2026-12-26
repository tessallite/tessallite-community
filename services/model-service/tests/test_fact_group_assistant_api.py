"""Fact-group assistant API (revival plan Lane 3a): items for the draft model."""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from shared.db.models import Model

from .conftest import TEST_MODEL_ID, TEST_PROJECT_ID, async_gen_from, client, make_mock_db, make_model  # noqa: F401
from .result_fakes import FakeResult

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/fact-group-assistant"


def _db():
    fact, dim = uuid.uuid4(), uuid.uuid4()
    tables = [
        types.SimpleNamespace(id=fact, table_type="fact", alias_of_table_id=None,
                              physical_name="s.f", alias="f", display_name="Sales"),
        types.SimpleNamespace(id=dim, table_type="dimension", alias_of_table_id=None,
                              physical_name="s.d", alias="d", display_name="Region"),
    ]
    joins = [types.SimpleNamespace(id=uuid.uuid4(), left_table_id=fact, right_table_id=dim,
                                   left_column_id=None, right_column_id=None,
                                   cardinality="many_to_one", join_type="left")]
    group = types.SimpleNamespace(
        id=uuid.uuid4(), name="Sales",
        table_bindings=[types.SimpleNamespace(model_table_id=fact)],
    )
    db = make_mock_db()
    model = make_model()
    db.get = AsyncMock(side_effect=lambda cls, _key: model if cls is Model else None)

    async def _execute(statement, *_a, **_k):
        text = str(statement)
        if "FROM model_tables" in text:
            return FakeResult(tables)
        if "FROM joins" in text:
            return FakeResult(joins)
        if "FROM fact_groups" in text:
            return FakeResult([group])
        return FakeResult([])

    db.execute = AsyncMock(side_effect=_execute)
    return db, dim


@pytest.mark.asyncio
async def test_draft_group_missing_its_dimension_is_listed_with_the_add_option(client):  # noqa: F811
    db, dim = _db()
    with patch("src.api.fact_group_assistant.get_tenant_db", async_gen_from(db)), \
            patch("src.api._scope.get_tenant_db", async_gen_from(db), create=True):
        response = await client.get(PREFIX)
    assert response.status_code == 200, response.text
    body = response.json()
    [item] = body["items"]
    assert item["kind"] == "table_outside_group"
    assert item["options"] == [{"code": "add_tables", "table_ids": [str(dim)]}]
    assert body["blocking"] == 0
    assert body["decisions"] == []


@pytest.mark.asyncio
async def test_bug_10487_oversized_decision_evidence_is_refused_before_storage(client):  # noqa: F811
    db, _dim = _db()
    body = {
        "item_key": "k", "item_kind": "table_outside_group", "option_code": "add_tables",
        "option": {"code": "add_tables"},
        "evidence": {"proofs": ["x" * (64 * 1024)]},
    }
    with patch("src.api.fact_group_assistant.get_tenant_db", async_gen_from(db)):
        response = await client.post(f"{PREFIX}/decisions", json=body)
    assert response.status_code == 422, response.text
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


def test_bug_10487_normal_editor_evidence_is_accepted():
    from src.api.fact_group_assistant import AssistantDecisionCreate

    decision = AssistantDecisionCreate(
        item_key="k", item_kind="k", option_code="add_tables",
        option={"code": "add_tables", "table_ids": [str(uuid.uuid4())]},
        evidence={"severity": "warning", "situation": "s", "table_ids": [], "join_ids": [],
                  "proofs": [{"key": "p", "proof": {"measured": True}}] * 50},
    )
    assert len(decision.evidence["proofs"]) == 50


# ---------------------------------------------------------------------------
# Bug-10504: /apply has the same auth, RBAC and project/model scoping as the
# per-object writes it replaces.
# ---------------------------------------------------------------------------

_APPLY_BODY = {
    "decision": {"item_key": "k", "item_kind": "table_outside_group", "option_code": "add_tables"},
    "operations": [{"op": "delete_join", "join_id": str(uuid.uuid4())}],
}
_BASE = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}"
#: (route, handler module, body) — the apply route and two per-object writes it runs.
_WRITES = [
    ("/fact-group-assistant/apply", "src.api.fact_group_assistant", _APPLY_BODY),
    ("/fact-groups", "src.api.fact_groups", {"name": "G"}),
    ("/joins", "src.api.joins", {
        "left_table_id": str(uuid.uuid4()), "right_table_id": str(uuid.uuid4()),
        "left_column_name": "a", "right_column_name": "b",
    }),
]


def _viewer_rbac_db():
    binding = types.SimpleNamespace(id=uuid.uuid4(), role="viewer", model_id=None,
                                    project_id=None, user_identity="*")

    class _Result:
        def scalar_one_or_none(self):
            return binding

        def first(self):
            return (binding.id,)

    class _DB:
        async def execute(self, *_a, **_k):
            return _Result()

    return _DB()


@pytest.mark.asyncio
@pytest.mark.parametrize("path,module,body", _WRITES)
async def test_bug_10504_viewer_is_refused_like_the_per_object_writes(client, path, module, body):  # noqa: F811
    db = make_mock_db()
    with patch("src.auth.rbac.get_tenant_db", async_gen_from(_viewer_rbac_db())), \
            patch(f"{module}.get_tenant_db", async_gen_from(db)):
        response = await client.post(f"{_BASE}{path}", json=body)
    assert response.status_code == 403, response.text
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("path,module,body", _WRITES)
async def test_bug_10504_model_outside_the_path_project_is_404_like_the_per_object_writes(
    client, path, module, body,  # noqa: F811
):
    db = make_mock_db()
    foreign = make_model(project_id=uuid.uuid4())
    db.get = AsyncMock(side_effect=lambda cls, _key: foreign if cls is Model else None)
    with patch(f"{module}.get_tenant_db", async_gen_from(db)):
        response = await client.post(f"{_BASE}{path}", json=body)
    assert response.status_code == 404, response.text
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


def test_bug_10504_apply_route_takes_the_same_dependencies_as_the_per_object_writes(registered_app):
    """modeler role gate and the embed-user refusal, exactly as fact-groups/joins."""
    from fastapi.routing import APIRoute

    from src.auth.middleware import forbid_embed_user

    def _route(path, method="POST"):
        return next(
            r for r in registered_app.routes
            if isinstance(r, APIRoute) and r.path.endswith(path) and method in r.methods
        )

    def _shape(route):
        role_gates = [
            getattr(d.call, "__qualname__", "") for d in route.dependant.dependencies
            if "require_role" in getattr(d.call, "__qualname__", "")
        ]
        closure_roles = [
            c.cell_contents for d in route.dependant.dependencies
            if "require_role" in getattr(d.call, "__qualname__", "")
            for c in (d.call.__closure__ or ()) if isinstance(c.cell_contents, str)
        ]
        embed = any(d.call is forbid_embed_user for d in route.dependant.dependencies)
        return role_gates, closure_roles, embed

    apply = _shape(_route("/fact-group-assistant/apply"))
    assert apply == _shape(_route("/fact-groups"))
    assert apply == _shape(_route("/joins"))
    assert apply[1] == ["explore", "modeler"] and apply[2] is True


@pytest.mark.asyncio
async def test_preview_refuses_a_keyless_fact_before_executing_a_probe(client):  # noqa: F811
    """Bug-13702: a missing declared key is an actionable 422, before source execution."""
    from shared.semantic.fact_group_assistant import PathPair

    db, dim = _db()
    fact = uuid.uuid4()
    pair = PathPair(str(fact), str(dim), ("orders",), ("shipping",))
    item = types.SimpleNamespace(key="paths", path_pairs=[pair])
    graph = {"tables": [{"id": fact}, {"id": dim}], "columns": []}
    context = ("postgresql", types.SimpleNamespace(id=uuid.uuid4()), "s.f", None)
    with (
        patch("src.api.fact_group_assistant.get_tenant_db", async_gen_from(db)),
        patch("src.api.fact_group_assistant._items_and_proofs", AsyncMock(return_value=(graph, [item], {}))),
        patch("src.api.fact_group_assistant._resolve_table_context", AsyncMock(return_value=context)),
        patch("src.api.fact_group_assistant._introspect_via_router", AsyncMock()) as probe,
    ):
        result = await client.post(
            f"{PREFIX}/preview",
            json={"item_key": item.key, "pair_key": pair.key},
            headers={"Authorization": "Bearer test-token"},
        )
    assert result.status_code == 422, result.text
    assert result.json()["detail"]["code"] == "ANCHOR_HAS_NO_KEY"
    probe.assert_not_awaited()
