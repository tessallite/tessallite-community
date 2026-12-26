"""Bug-8384: the ``deployed_only`` wiring on GET /named-sets, end to end.

The resolver unit tests (``test_named_set_deploy_resolver``) prove the pinning
rules. These prove the rules are actually REACHED from the HTTP route the
gateway calls — the "producer fixed, consumer never wired" gap class. Each test
drives the real FastAPI route, not the resolver function.

The two behaviours that must NOT change: the model builder (no flag) keeps
seeing live drafts, and persona scoping still applies on top.
"""
from __future__ import annotations

import asyncio
import json
import time
import types
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from shared.middleware.internal_bypass import internal_request_headers
from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION
from shared.semantic.named_set_deadline import NAMED_SET_DEADLINE_HEADER

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    TEST_USER_ID,
    async_gen_from,
    client,  # noqa: F401 -- pytest fixture
    make_mock_db,
    make_model,
    routed_execute,
)

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/named-sets"

DEPLOYED_EXPR = "{ TopCount([Customer].[Customer].Members, 10, [Measures].[Revenue]) }"
DRAFT_EXPR = "{ TopCount([Customer].[Customer].Members, 500, [Measures].[Margin]) }"

NS_ID = uuid.uuid4()
VERSION_ID = uuid.uuid4()


def _live_set(set_id=NS_ID, *, expression=DRAFT_EXPR, name="Top Customers"):
    """The LIVE row, carrying an undeployed draft edit by default."""
    return types.SimpleNamespace(
        id=set_id,
        model_id=TEST_MODEL_ID,
        name=name,
        display_name=name,
        description=None,
        display_folder=None,
        scope=1,
        expression=expression,
        dimensions=None,
        builder_definition=None,
        list_type="advanced_mdx",
        certification_status="certified",
        replacement_id=None,
        owner_user_id="owner@acme.com",
        created_at=NOW,
        updated_at=NOW,
    )


def _snapshot_row(set_id=NS_ID, *, expression=DEPLOYED_EXPR, name="Top Customers"):
    return {
        "id": str(set_id),
        "model_id": str(TEST_MODEL_ID),
        "name": name,
        "display_name": name,
        "description": None,
        "display_folder": None,
        "scope": 1,
        "expression": expression,
        "dimensions": None,
        "builder_definition": None,
        "list_type": "advanced_mdx",
        "certification_status": "certified",
        "owner_user_id": "stale@acme.com",
    }


def _deployed_model():
    model = make_model()
    model.deployed_version_id = VERSION_ID
    model.deploy_epoch = 3
    return model


def _version(named_set_rows):
    return types.SimpleNamespace(
        id=VERSION_ID,
        model_id=TEST_MODEL_ID,
        snapshot_json={
            "schema_version": 1,
            "dimensions": [{"id": str(uuid.uuid4()), "name": "Customer"}],
            "measures": [{"id": str(uuid.uuid4()), "name": "Revenue"}],
            "named_sets": named_set_rows,
        },
    )


def _db(*, model, version, live_sets, dim_rows=(), certification_events=(), access_bindings=()):
    db = make_mock_db()
    # ensure_model_in_project -> db.get(Model, ...); then the resolver ->
    # db.get(ModelVersion, ...).
    db.get = AsyncMock(side_effect=[model, version, model])
    # Answer per STATEMENT: the route reads named_sets (and dimensions, under a
    # persona), while rbac.caller_has_role reads user_access_bindings.
    db.execute = AsyncMock(
        side_effect=routed_execute(
            named_sets=live_sets, dimensions=dim_rows, measures=[("Revenue", "sum")],
            named_set_versions=certification_events,
            user_access_bindings=access_bindings,
        )
    )
    return db


def _field_surface(request, persona_id=None):
    assert request.url.params["expected_deployed_version_id"] == str(VERSION_ID)
    return httpx.Response(200, json={
        "model_id": str(TEST_MODEL_ID), "deployed_version_id": str(VERSION_ID),
        "persona_id": str(persona_id) if persona_id else None, "fact_group_id": None,
        "measures": [], "dimensions": [], "hierarchies": [], "columns": [],
        "user_defined_attributes": [], "targets": [],
    })


@pytest.mark.asyncio
async def test_deployed_only_serves_the_deployed_expression_not_the_draft(client):
    """The leak, at the route the gateway calls."""
    db = _db(
        model=_deployed_model(),
        version=_version([_snapshot_row()]),
        live_sets=[_live_set()],
        dim_rows=[("RenamedCustomer",)],
    )
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_set_visibility.probe_binds", new=AsyncMock(return_value=True)),
        patch(
            "src.api.named_sets.resolve_effective_persona",
            new=AsyncMock(return_value=None),
        ),
    ):
        resp = await client.get(f"{PREFIX}?deployed_only=true")

    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["expression"] == DEPLOYED_EXPR
    assert data[0]["expression"] != DRAFT_EXPR
    assert data[0]["certification_status"] == "certified"
    assert data[0]["owner_user_id"] == "owner@acme.com"


@pytest.mark.asyncio
async def test_catalogue_refuses_when_the_deployment_changes_before_binding(client):
    db = _db(model=_deployed_model(), version=_version([_snapshot_row()]), live_sets=[_live_set()])
    async_client = httpx.AsyncClient

    def explain(request):
        # The field names still bind on the new deployment, but the router
        # rejects a request pinned to the version the catalogue just read.
        if json.loads(request.content).get("expected_deployed_version_id") == str(VERSION_ID):
            return httpx.Response(409)
        return httpx.Response(200, json={"verdicts": [True]})

    def router_client(**kwargs):
        return async_client(transport=httpx.MockTransport(explain), **kwargs)

    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=None)),
        patch("src.api.named_set_visibility.httpx.AsyncClient", new=router_client),
    ):
        resp = await client.get(f"{PREFIX}?deployed_only=true", headers=internal_request_headers())

    assert resp.status_code == 409
    assert resp.json()["detail"] == "Deployed model changed; reload its field surface"


@pytest.mark.asyncio
async def test_builder_without_the_flag_still_sees_the_live_draft(client):
    """Modellers must keep seeing their own in-progress edits."""
    db = _db(
        model=_deployed_model(),
        version=_version([_snapshot_row()]),
        live_sets=[_live_set()],
    )
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.caller_has_role", new=AsyncMock(return_value=True)),
        patch(
            "src.api.named_sets.resolve_effective_persona",
            new=AsyncMock(return_value=None),
        ),
    ):
        resp = await client.get(PREFIX)

    assert resp.status_code == 200
    assert resp.json()[0]["expression"] == DRAFT_EXPR


@pytest.mark.asyncio
async def test_set_created_since_last_deploy_is_absent_from_the_bi_listing(client):
    db = _db(
        model=_deployed_model(),
        # Snapshot pins a different set -> the live one was never deployed.
        version=_version([_snapshot_row(uuid.uuid4(), name="Other")]),
        live_sets=[_live_set()],
    )
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch(
            "src.api.named_sets.resolve_effective_persona",
            new=AsyncMock(return_value=None),
        ),
    ):
        resp = await client.get(f"{PREFIX}?deployed_only=true")

    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_undeployed_model_serves_no_sets_to_bi(client):
    model = make_model()  # deployed_version_id is None
    db = _db(model=model, version=None, live_sets=[_live_set()])
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch(
            "src.api.named_sets.resolve_effective_persona",
            new=AsyncMock(return_value=None),
        ),
    ):
        resp = await client.get(f"{PREFIX}?deployed_only=true")

    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("future_version", [False, True], ids=["empty", "newer-format"])
async def test_invalid_deployed_snapshot_fails_closed_with_409(client, future_version):
    """Never fall back to live drafts when the deployed authority is unusable."""
    version = _version([_snapshot_row()])
    version.snapshot_json = (
        {**version.snapshot_json, "schema_version": SNAPSHOT_SCHEMA_VERSION + 1}
        if future_version else {"schema_version": 1}
    )
    db = _db(
        model=_deployed_model(), version=version, live_sets=[_live_set()],
    )
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch(
            "src.api.named_sets.resolve_effective_persona",
            new=AsyncMock(return_value=None),
        ),
    ):
        resp = await client.get(f"{PREFIX}?deployed_only=true")

    assert resp.status_code == 409
    assert "DEPLOYED_SNAPSHOT_INVALID" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "explicit_null"), [
    ("name", False), ("expression", False), ("scope", True),
])
async def test_invalid_named_set_definition_returns_conflict(client, field, explicit_null):
    row = _snapshot_row()
    if explicit_null:
        row[field] = None
    else:
        del row[field]
    db = _db(model=_deployed_model(), version=_version([row]), live_sets=[_live_set()])

    with patch("src.api.named_sets.get_tenant_db", async_gen_from(db)):
        resp = await client.get(f"{PREFIX}?deployed_only=true")

    assert resp.status_code == 409
    assert f"DEPLOYED_SNAPSHOT_INVALID: named_sets.{field}" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_status", ["unknown", None, ["certified"]])
async def test_invalid_published_certification_returns_conflict_for_viewer(client, invalid_status):
    row = _snapshot_row()
    row["certification_status"] = invalid_status
    db = _db(model=_deployed_model(), version=_version([row]), live_sets=[_live_set()])

    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.caller_has_role", new=AsyncMock(return_value=False)),
        patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=None)),
    ):
        resp = await client.get(f"{PREFIX}?deployed_only=true")

    assert resp.status_code == 409
    assert "DEPLOYED_SNAPSHOT_INVALID" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_persona_scope_still_applies_on_top_of_deployed_pinning(client):
    """The persona gate must judge the SERVED definition, not the draft.

    The live draft references Product (in persona scope); the deployed
    definition references Customer (out of scope). What the client would
    actually receive is the deployed one, so it must be filtered out.
    """
    product_dim_id = uuid.uuid4()
    customer_dim_id = uuid.uuid4()
    persona = types.SimpleNamespace(
        id=uuid.uuid4(),
        model_id=TEST_MODEL_ID,
        name="restricted",
        slug="restricted",
        included_dimension_ids=[str(product_dim_id)],  # excludes Customer
        includes_hidden_columns=False,
        audience_roles=[],
        default_filters={},
    )
    live = _live_set(expression="{ [Product].[Product].Members }")
    snap = _snapshot_row(expression="{ [Customer].[Customer].Members }")

    db = _db(
        model=_deployed_model(),
        version=_version([snap]),
        live_sets=[live],
        dim_rows=[("Product",), ("Customer",)],
    )

    async def _gate(*, model_id, sql, persona_id, bearer, **_scope):
        # Bug-9877: what query-router /explain answers for this persona — the
        # probe over the DEPLOYED definition projects Customer, which the
        # allow-list excludes.
        return '"customer"' not in sql.lower()

    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch(
            "src.api.named_sets.resolve_effective_persona",
            new=AsyncMock(return_value=persona),
        ),
        patch("src.api.named_set_visibility.probe_binds", new=_gate),
    ):
        resp = await client.get(f"{PREFIX}?deployed_only=true&persona_id={persona.id}")

    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_hierarchy_level_set_binds_over_the_deployed_hierarchies(client):
    """The deployed hierarchies are part of the binding surface (Bug-17622).

    Bug-13736 and Bug-14735: use the deployed level and prove every part
    of the member path, including ancestor keys.
    A certified set over a level that no ordinary dimension supplies is listed
    for a persona the router binds it for and withheld from one it refuses; a
    draft over the same level is not served to a consumer (Bug-15917).
    """
    level = "{ [Hierarchies].[Geography].[Area].Members }"
    ancestor_path = "{ [Hierarchies].[Geography].[Area].&[EU]&[North] }"
    unknown_qualifier = "{ [Hierarchies].[Geography].[Area].[Unknown].Members }"
    invalid_measure = "Filter([Hierarchies].[Geography].[Area].Members, [Measures].[Revenue].[Unknown] > 0)"
    additional = [
        (uuid.uuid4(), "Areas by country", ancestor_path),
        (uuid.uuid4(), "Unknown qualifier", unknown_qualifier),
        (uuid.uuid4(), "Unknown measure qualifier", invalid_measure),
    ]
    draft_id = uuid.uuid4()
    version = _version([
        _snapshot_row(expression=level, name="Areas"),
        *[_snapshot_row(row_id, expression=expression, name=name) for row_id, name, expression in additional],
        {**_snapshot_row(draft_id, expression=level, name="Draft Areas"), "certification_status": "draft"},
    ])
    version.snapshot_json["measures"] = [{"name": "Revenue", "default_agg": "sum"}]
    version.snapshot_json["hierarchies"] = [{
        "id": str(uuid.uuid4()), "name": "Geography", "levels": [{
            "id": str(uuid.uuid4()), "name": "Country", "ordinal": 0,
            "key_attribute_source": "physical_column", "key_attribute_id": str(uuid.uuid4()),
        }, {
            "id": str(uuid.uuid4()), "name": "Area", "ordinal": 1,
            "key_attribute_source": "physical_column", "key_attribute_id": str(uuid.uuid4()),
        }],
    }]
    draft = _live_set(draft_id, expression=level, name="Draft Areas")
    draft.certification_status = "draft"
    live = [
        _live_set(expression=level, name="Areas"), draft,
        *[_live_set(row_id, expression=expression, name=name) for row_id, name, expression in additional],
    ]
    personas = [
        types.SimpleNamespace(
            id=uuid.uuid4(), model_id=TEST_MODEL_ID, name=slug, slug=slug, included_dimension_ids=[],
            includes_hidden_columns=False, audience_roles=[], default_filters={},
        )
        for slug in ("allowed", "restricted", "area_only")
    ]

    async def router_explain(*, model_id, sql, persona_id, bearer, **_scope):
        # What query-router /explain answers: only the restricted persona's
        # model query withholds the level.
        if persona_id == str(personas[1].id):
            return '"Geography.Area"' not in sql
        if persona_id == str(personas[2].id):
            return '"Geography.Country"' not in sql
        return True

    listed = {}
    for persona in personas:
        db = _db(model=_deployed_model(), version=version, live_sets=live)
        with (
            patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
            patch("src.api.named_sets.caller_has_role", new=AsyncMock(return_value=False)),
            patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=persona)),
            patch("src.api.named_set_visibility.probe_binds", new=router_explain),
        ):
            resp = await client.get(f"{PREFIX}?deployed_only=true&persona_id={persona.id}")
        assert resp.status_code == 200, resp.text
        listed[persona.slug] = {row["name"] for row in resp.json()}

    assert listed == {"allowed": {"Areas", "Areas by country"}, "restricted": set(), "area_only": {"Areas"}}


@pytest.mark.parametrize("unavailable", [
    None, "parser", "snapshot", "security", "deployment changed", "publication advanced", "slow definition",
    "worker startup",
])
async def test_named_set_reads_are_independent_of_withheld_identity(client, monkeypatch, unavailable):
    from shared.db.models import Model, ModelVersion, NamedSet
    from shared.schemas.domains.governance_advanced import NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL
    from src.api import named_set_preparation, named_set_visibility, named_set_worker, named_sets
    from shared.tests.named_set_boundary import unavailable_mdx_parser

    persona = types.SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(named_sets, "resolve_effective_persona", AsyncMock(return_value=persona))
    monkeypatch.setattr(named_sets, "caller_has_role", AsyncMock(return_value=False))
    monkeypatch.setattr(named_set_visibility, "probe_binds", AsyncMock(return_value=False))
    if unavailable == "parser":
        monkeypatch.setattr(named_set_preparation, "_nested_references", unavailable_mdx_parser)
        monkeypatch.setattr(named_sets, "expand_named_set_expression", unavailable_mdx_parser)
    elif unavailable == "worker startup":
        monkeypatch.setattr(named_set_worker, "_start_worker", AsyncMock(side_effect=BlockingIOError))

    def read(method, path, **kwargs):
        model, version, live = _deployed_model(), _version([_snapshot_row()]), _live_set()
        db = _db(model=model, version=version, live_sets=[live])
        rows_by_identity = {
            (Model, TEST_MODEL_ID): model,
            (ModelVersion, VERSION_ID): version,
            (NamedSet, NS_ID): live,
        }

        def get(model_class, identity, *, populate_existing=False):
            if populate_existing and unavailable == "publication advanced":
                return types.SimpleNamespace(deploy_epoch=model.deploy_epoch + 1, deployed_version_id=uuid.uuid4())
            return rows_by_identity.get((model_class, identity))

        db.get = AsyncMock(side_effect=get)
        monkeypatch.setattr(named_sets, "get_tenant_db", async_gen_from(db))
        return client.request(method, path, **kwargs)

    async_client = httpx.AsyncClient

    async def explain(request):
        if request.method == "GET":
            if unavailable == "snapshot":
                return httpx.Response(409)
            if unavailable == "security":
                return httpx.Response(503)
            if unavailable == "deployment changed":
                return httpx.Response(409, json={"detail": NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL})
            return _field_surface(request, persona.id)
        statements = json.loads(request.content)["statements"]
        if unavailable == "publication advanced":
            return httpx.Response(409, json={"detail": NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL})
        if unavailable == "slow definition" and any('"revenue"' in sql.lower() for sql in statements):
            await asyncio.Event().wait()
        return httpx.Response(200, json={
            "verdicts": [False] * len(statements),
        })

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(explain), **kwargs,
    ))
    monkeypatch.setattr(named_sets, "system_snapshot_get", lambda _key: 60)
    expected_status = 503 if unavailable == "parser" else 404
    expected_detail = "Governed compatibility unavailable" if expected_status == 503 else "Named set not found"
    missing_id = uuid.uuid4()
    for method, suffix in (("GET", ""), ("POST", "/preview"), ("GET", "/versions")):
        withheld = await read(method, f"{PREFIX}/{NS_ID}{suffix}")
        absent = await read(method, f"{PREFIX}/{missing_id}{suffix}")
        assert withheld.status_code == absent.status_code == expected_status
        assert withheld.json() == absent.json() == {"detail": expected_detail}

    expected_status = {
        "snapshot": 409, "security": 503, "deployment changed": 409, "publication advanced": 409,
        "worker startup": 503,
    }.get(unavailable, 200)
    expected_detail = (
        NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL if unavailable in {"deployment changed", "publication advanced"}
        else "Governed compatibility unavailable" if unavailable == "worker startup"
        else "Governed field surface unavailable"
    )
    for scope in ({}, {"sql_catalogue": "true", "expected_deployed_version_id": str(VERSION_ID)}):
        for name in ("Top Customers", "Missing Set"):
            # Apply the same bounded request to every identity and fault.
            # Middleware scheduling must not mask the field-surface refusal.
            budget = 10.0
            headers = {**internal_request_headers(), NAMED_SET_DEADLINE_HEADER: str(time.time() + budget)}
            async with asyncio.timeout(budget):
                response = await read(
                    "GET", PREFIX, headers=headers,
                    params={"deployed_only": "true", "reference_name": name, **scope},
                )
            assert response.status_code == expected_status
            assert response.json() == ([] if expected_status == 200 else {"detail": expected_detail})


@pytest.mark.parametrize("stall_at", ["preparation", "binding"])
async def test_reference_lookup_preserves_independent_verdicts(client, monkeypatch, stall_at):
    """Bug-16928: an unproved definition cannot erase a sibling's proof."""
    child_id = uuid.uuid4()
    unrelated_id = uuid.uuid4()
    sql_only_id = uuid.uuid4()
    dependant_id = uuid.uuid4()
    parent = _live_set(name="Draft Parent")
    child = _live_set(child_id, name="Child Set")
    unrelated = _live_set(unrelated_id, name="Early_Set")
    sql_only = _live_set(sql_only_id, name="SQL List")
    dependant = _live_set(dependant_id, name="Dependant Set")
    if stall_at == "preparation":
        # Published SQL-backed MDX definitions consult persona relations
        # before sending their saved query to Explain.
        unavailable_expression = ""
        unavailable_definition = {
            "type": "sql_query", "saved_query": "SELECT unavailable_field FROM modely",
        }

        async def stalled_relations(*_args):
            await asyncio.Event().wait()

        monkeypatch.setattr("src.api.named_sets.saved_query_persona_relations", stalled_relations)
    else:
        unavailable_expression = DEPLOYED_EXPR
        unavailable_definition = None
    snapshot_rows = [
        _snapshot_row(name="Published Parent", expression="{[Child Set]}"),
        _snapshot_row(child_id, name="Child Set", expression="{[Customer].[Customer].Members}"),
        {**_snapshot_row(sql_only_id, name="SQL List", expression=""),
         "list_type": "sql_fixed", "builder_definition": {
             "type": "sql_query", "saved_query": "SELECT unavailable_field FROM modely",
         }},
    ]
    if stall_at == "binding":
        snapshot_rows.append(_snapshot_row(
            dependant_id, name="Dependant Set", expression="Union([Segment].Members, Early_Set)",
        ))
    persona = types.SimpleNamespace(id=uuid.uuid4())
    async_client = httpx.AsyncClient
    batches = []

    async def explain(request):
        if request.method == "GET":
            return _field_surface(request, persona.id)
        packet = json.loads(request.content)
        batches.append(packet)
        sql = " ".join(packet["statements"]).lower()
        if '"revenue"' in sql and '"segment"' not in sql:
            await asyncio.Event().wait()
        return httpx.Response(200, json={"verdicts": ["unavailable_field" not in sql] * len(packet["statements"])})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(explain), **kwargs,
    ))

    def catalogue_db(rows):
        version = _version(rows)
        version.snapshot_json["dimensions"].append({"id": str(uuid.uuid4()), "name": "Segment"})
        return _db(
            model=_deployed_model(), version=version,
            live_sets=[parent, child, unrelated, sql_only, dependant], dim_rows=[("Customer",)],
        )

    responses = []
    references = ["SQL List", "Early_Set", "published parent", "Dependant Set"]
    for rows in (
        snapshot_rows,
        [*snapshot_rows, {**_snapshot_row(
            unrelated_id, name="Early_Set", expression=unavailable_expression,
        ), "builder_definition": unavailable_definition}],
    ):
        with patch("src.api.named_sets.get_tenant_db", async_gen_from(catalogue_db(rows))):
            resp = await client.get(PREFIX, params={
                "deployed_only": "true", "persona_id": str(persona.id), "reference_name": references,
            })
        assert resp.status_code == 200
        responses.append(resp.json())

    assert responses[0] == responses[1]
    assert [row["name"] for row in responses[0]] == ["Child Set", "Published Parent"]
    assert all(batch["persona_id"] == str(persona.id) for batch in batches)
    assert all(batch["expected_deployed_version_id"] == str(VERSION_ID) for batch in batches)


async def test_reference_lookup_uses_the_proof_for_the_definition_it_returns(client, monkeypatch):
    first_id = uuid.UUID(int=1)
    second_id = uuid.UUID(int=2)
    rows = [
        _snapshot_row(first_id, name="Customer Set", expression=DEPLOYED_EXPR),
        _snapshot_row(second_id, name="customer set", expression="{[Customer].[Customer].Members}"),
    ]
    db = _db(
        model=_deployed_model(), version=_version(rows),
        live_sets=[_live_set(first_id, name="Customer Set"), _live_set(second_id, name="customer set")],
    )
    async_client = httpx.AsyncClient

    def explain(request):
        if request.method == "GET":
            return _field_surface(request)
        body = json.loads(request.content)
        return httpx.Response(200, json={
            "verdicts": ['"revenue"' not in sql.lower() for sql in body["statements"]],
        })

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(explain), **kwargs,
    ))
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=None)),
    ):
        response = await client.get(PREFIX, params={
            "deployed_only": "true", "reference_name": "CUSTOMER SET",
        })

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "deployed_only", "bi_request", "expected_expression"),
    [
        pytest.param("modeler", False, False, DRAFT_EXPR, id="modeller-draft"),
        pytest.param("viewer", False, False, DEPLOYED_EXPR, id="viewer-draft-request"),
        pytest.param("viewer", True, False, DEPLOYED_EXPR, id="viewer-published-request"),
        pytest.param("viewer", True, True, None, id="bi-discovery"),
    ],
)
async def test_deprecated_publication_is_hidden_from_bi_discovery(
    client, role, deployed_only, bi_request, expected_expression,
):
    live_set = _live_set()
    live_set.certification_status = "deprecated"
    binding = types.SimpleNamespace(
        user_identity=TEST_USER_ID, project_id=TEST_PROJECT_ID, model_id=TEST_MODEL_ID,
        role=role, source="manual",
    )
    db = _db(
        model=_deployed_model(), version=_version([_snapshot_row()]), live_sets=[live_set],
        dim_rows=[("Customer",)],
        certification_events=[(NS_ID, 1, "deprecated", False, 1, False, None, str(VERSION_ID), 1, None)],
        access_bindings=[binding],
    )
    with (
        patch("src.auth.rbac.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_set_visibility.probe_binds", new=AsyncMock(return_value=True)),
        patch("src.api.named_sets.resolve_effective_persona", new=AsyncMock(return_value=None)),
    ):
        response = await client.get(
            PREFIX, params={"deployed_only": str(deployed_only).lower()},
            headers=internal_request_headers() if bi_request else {},
        )

    assert response.status_code == 200
    expected = [] if expected_expression is None else [(live_set.name, "deprecated", expected_expression)]
    assert [
        (row["name"], row["certification_status"], row["expression"]) for row in response.json()
    ] == expected
