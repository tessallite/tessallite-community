"""Bug-5963: named-set listing and preview must honour the active persona.

Bug-9877 changed the BASIS of the decision, not the behaviour asserted here.
The set's definition is turned into the model query it layers on and that
query is submitted to the query-router persona path; visible iff it binds. The
router hop is stubbed below with a gate that mirrors what ``/explain`` does
with an allow-list, so these stay route-level behaviour tests.

Tests that:
1. Listing filters out a named set built on a dimension outside the
   persona's ``included_dimension_ids`` allow-list.
2. Listing keeps a named set whose referenced dimension is in scope.
3. Preview 404s for an out-of-scope named set (same gate KPI evaluation
   uses for out-of-scope KPIs).
4. A dynamic (topN/filter) preview forwards persona_id to the router so
   the query executes under the same row-level security as KPI/plugin
   execution instead of running persona-blind.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,
    make_mock_db,
    make_model,
    routed_execute,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def author_preview(monkeypatch, preview_author):
    # These DB fixtures omit access bindings; keep the preview on the
    # authoring path while the tests exercise the persona bind verdict.
    monkeypatch.setattr(
        "src.api.named_sets.caller_has_role", AsyncMock(return_value=True),
    )

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/named-sets"


def _bind_gate(allowed_dimension_names: set[str]):
    """Stand in for query-router ``/explain``'s persona gate.

    Refuses the probe when it projects a dimension outside the allow-list —
    the same verdict the real gate reaches, without the HTTP hop.
    """
    async def _probe(*, model_id, sql, persona_id, bearer, **_scope):
        lowered = sql.lower()
        for name in ("customer", "region", "product"):
            if f'"{name}"' in lowered and name not in allowed_dimension_names:
                return False
        return True
    return _probe


def _make_persona(*, included_dimension_ids: list | None = None):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        name="restricted",
        slug="restricted",
        included_dimension_ids=included_dimension_ids or [],
        includes_hidden_columns=False,
        audience_roles=[],
        default_filters={},
    )


def _named_set(*, expression: str = "{ [Customer].[Customer].Members }"):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        name="Customer Set",
        display_name="Customer Set",
        description=None,
        display_folder=None,
        scope=1,
        expression=expression,
        dimensions=None,
        builder_definition=None,
        list_type="advanced_mdx",
        certification_status="draft",
        owner_user_id=None,
        created_at=NOW,
        updated_at=NOW,
    )


def _deployed_set_db(*named_sets):
    model = make_model()
    model.deployed_version_id = uuid.uuid4()
    version = types.SimpleNamespace(
        model_id=model.id,
        snapshot_json={
            "schema_version": 1,
            "dimensions": [{"name": "Customer"}, {"name": "Region"}],
            "measures": [{"name": "Revenue", "default_agg": "sum"}],
            "named_sets": [{**vars(ns), "id": str(ns.id), "model_id": str(model.id)} for ns in named_sets],
        },
    )
    db = make_mock_db()
    db.get = AsyncMock(side_effect=[model, version])
    db.execute = AsyncMock(side_effect=routed_execute(named_sets=list(named_sets)))
    return db


@pytest.mark.asyncio
async def test_list_named_sets_filters_out_of_persona_scope(client):
    ns = _named_set(expression="{ [Customer].[Customer].Members }")
    persona = _make_persona(included_dimension_ids=[str(uuid.uuid4())])  # excludes Customer

    db = _deployed_set_db(ns)

    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.caller_has_role", new=AsyncMock(return_value=True)),
        patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=persona)),
        patch("src.api.named_set_visibility.probe_binds", _bind_gate(set())),
    ):
        resp = await client.get(f"{PREFIX}?persona_id={persona.id}")

    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_list_named_sets_keeps_in_scope_set(client):
    customer_dim_id = uuid.uuid4()
    ns = _named_set(expression="{ [Customer].[Customer].Members }")
    persona = _make_persona(included_dimension_ids=[str(customer_dim_id)])

    db = _deployed_set_db(ns)

    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.caller_has_role", new=AsyncMock(return_value=True)),
        patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=persona)),
        patch("src.api.named_set_visibility.probe_binds", _bind_gate({"customer"})),
    ):
        resp = await client.get(f"{PREFIX}?persona_id={persona.id}")

    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["name"] == "Customer Set"


@pytest.mark.asyncio
async def test_preview_named_set_404_when_persona_excludes_dimension(client, author_preview):
    ns = _named_set(expression="{ [Customer].[Customer].Members }")
    persona = _make_persona(included_dimension_ids=[str(uuid.uuid4())])  # excludes Customer

    db = _deployed_set_db(ns)

    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=persona)),
        patch("src.api.named_set_visibility.probe_binds", _bind_gate(set())),
    ):
        resp = await client.post(f"{PREFIX}/{ns.id}/preview?persona_id={persona.id}")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_one_list_checks_only_itself_and_an_outage_hides_which_lists_exist(client, author_preview):
    """Bug-19502: one list is answered without checking the others. A hidden
    and an unknown list still give the same answer, also during an outage."""
    wanted, other = (_named_set(expression=f"{{ [{name}].[{name}].Members }}") for name in ("Customer", "Region"))
    other.name = "Region Set"
    persona = _make_persona(included_dimension_ids=[str(uuid.uuid4())])
    checked = []

    async def ask(named_set_id, allowed, *, outage=False):
        checked.clear()
        db = _deployed_set_db(wanted, other)

        async def probe(*, sql, **scope):
            checked.append(sql)
            if outage:
                raise HTTPException(status_code=503, detail="Governed compatibility unavailable")
            return await _bind_gate(allowed)(sql=sql, **scope)

        with (
            patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
            patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=persona)),
            patch("src.api.named_set_visibility.probe_binds", probe),
        ):
            answer = await client.get(f"{PREFIX}/{named_set_id}?persona_id={persona.id}")
        return answer.status_code, answer.json()

    status, body = await ask(wanted.id, {"customer", "region"})
    assert (status, body["name"]) == (200, "Customer Set")
    assert len(checked) == 1 and '"customer"' in checked[0].lower()

    unknown = uuid.uuid4()
    hidden_answer = await ask(wanted.id, {"region"})
    assert hidden_answer == await ask(unknown, {"region"})
    assert hidden_answer[0] == 404
    hidden_outage = await ask(wanted.id, {"region"}, outage=True)
    assert hidden_outage == await ask(unknown, {"region"}, outage=True)
    assert hidden_outage[0] == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("client_kind", [None, "plugin"])
async def test_preview_named_set_forwards_persona_id_to_router(client, author_preview, client_kind):
    """A dynamic (topN) preview must execute under the caller's persona so
    row-level security applies to the member universe, not the
    unrestricted default context (F-025-03)."""
    ns = _named_set()
    ns.builder_definition = {
        "type": "topN", "entity": "Customer", "count": 5,
        "measure": "Revenue", "direction": "top",
    }
    from shared.named_list_compiler import compile_definition
    ns.expression = compile_definition(ns.builder_definition)
    persona = _make_persona(included_dimension_ids=[])  # unrestricted

    db = _deployed_set_db(ns)

    params = {"persona_id": str(persona.id)}
    if client_kind:
        params["client_kind"] = client_kind

    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=persona)),
        patch(
            "src.api.named_sets._execute_via_router", autospec=True,
            return_value={"rows": [{"customer": "Acme"}]},
        ) as router,
        patch("src.api.named_set_visibility.probe_binds", _bind_gate({"customer"})),
    ):
        resp = await client.post(f"{PREFIX}/{ns.id}/preview", params=params)

    assert resp.status_code == 200
    assert [item["key"] for item in resp.json()["items"]] == ["Acme"]
    router.assert_awaited_once()
    assert router.await_args.kwargs["persona_id"] == str(persona.id)
    assert router.await_args.kwargs["client_kind"] == client_kind
