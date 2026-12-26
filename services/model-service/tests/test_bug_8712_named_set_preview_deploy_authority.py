"""Bug-8712: POST /named-sets/{id}/preview must serve the DEPLOYED definition.

This is the transport the ``deployed_only`` flag could not close on its own. The
list route's flag resolves a DEFINITION; this route BUILDS ITS RESULT from the
row's own ``builder_definition``/``expression``, and it returns MEMBERS that
``TESSALLITE.LISTBYID`` writes straight into worksheet cells and the agent quotes
back to a user. So an unpinned read here is not a catalogue-metadata leak: it
changes the values in someone's spreadsheet the moment a modeller edits an
expression, with no Deploy.

These tests assert the MEMBERS, not that a query parameter was sent — the
parameter is not the mechanism on this route. ``fixedMembers`` previews are
computed in-process (``_preview_from_builder``), so the real route code runs end
to end with no stub standing in for the thing under test.

Root contract: "the deployed snapshot is the contract; the live state is
editor-only" (F-013-01, architecture_model-versioning-and-deploy.md), applied to
named sets by Bug-8384.
"""
from __future__ import annotations

import json
import types
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from .conftest import (
    NOW,
    TEST_MODEL_ID,
    TEST_PROJECT_ID,
    async_gen_from,
    client,  # noqa: F401 -- pytest fixture
    make_mock_db,
    make_model,
    routed_execute,
)

from shared.named_list_compiler import compile_definition
from src.api import named_sets

pytestmark = pytest.mark.unit

PREFIX = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/named-sets"

NS_ID = uuid.uuid4()
VERSION_ID = uuid.uuid4()

# The published list an analyst's workbook is entitled to see.
DEPLOYED_MEMBERS = ["North", "South"]
# The modeller's in-progress edit. Never a consumer's business until Deploy.
DRAFT_MEMBERS = ["North", "South", "East", "West"]


def _builder(members: list[str]) -> dict:
    return {"type": "fixedMembers", "dimension": "Region", "members": members}


def _live_set(
    members: list[str] = DRAFT_MEMBERS,
    set_id: uuid.UUID = NS_ID,
    certification_status: str = "certified",
):
    return types.SimpleNamespace(
        id=set_id,
        model_id=TEST_MODEL_ID,
        name="Sales Regions",
        display_name="Sales Regions",
        description=None,
        display_folder=None,
        scope=1,
        expression=compile_definition(_builder(members)),
        dimensions="Region",
        builder_definition=_builder(members),
        list_type="fixed",
        certification_status=certification_status,
        replacement_id=None,
        owner_user_id="owner@acme.com",
        created_at=NOW,
        updated_at=NOW,
    )


def _snapshot_row(
    members: list[str] = DEPLOYED_MEMBERS, set_id: uuid.UUID = NS_ID, *,
    certification_status: str = "certified",
) -> dict:
    return {
        "id": str(set_id),
        "model_id": str(TEST_MODEL_ID),
        "name": "Sales Regions",
        "display_name": "Sales Regions",
        "description": None,
        "display_folder": None,
        "scope": 1,
        "expression": compile_definition(_builder(members)),
        "dimensions": "Region",
        "builder_definition": _builder(members),
        "list_type": "fixed",
        "certification_status": certification_status,
        "owner_user_id": "stale@acme.com",
    }


def _deployed_model():
    model = make_model()
    model.deployed_version_id = VERSION_ID
    model.deploy_epoch = 4
    return model


def _version(named_set_rows: list[dict]):
    return types.SimpleNamespace(
        id=VERSION_ID,
        model_id=TEST_MODEL_ID,
        snapshot_json={
            "schema_version": 1,
            "dimensions": [{"id": str(uuid.uuid4()), "name": "Region"}],
            "measures": [{"id": str(uuid.uuid4()), "name": "Revenue"}],
            "named_sets": named_set_rows,
        },
    )


def _db(*, model, live_set, version):
    from shared.db.models import Model, ModelVersion, NamedSet

    db = make_mock_db()
    db.get = AsyncMock(side_effect=lambda entity, _id: {
        Model: model, ModelVersion: version, NamedSet: live_set,
    }[entity])
    db.execute = AsyncMock(side_effect=routed_execute(named_sets=[live_set], dimensions=[("Region",)]))
    return db


def _captions(payload: dict) -> list[str]:
    return [item["caption"] for item in payload["items"]]


async def _preview(client, db, *, query: str, is_modeler: bool = True):  # noqa: F811
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch("src.api.named_sets.caller_has_role", new=AsyncMock(return_value=is_modeler)),
        patch("src.api.named_set_visibility.probe_binds", new=AsyncMock(return_value=True)),
        patch(
            "src.api.named_sets.resolve_effective_persona",
            new=AsyncMock(return_value=None),
        ),
    ):
        return await client.post(f"{PREFIX}/{NS_ID}/preview{query}")


@pytest.mark.asyncio
async def test_consumption_preview_returns_the_deployed_members_not_the_draft(client):  # noqa: F811
    """The leak itself: the members written into a worksheet cell."""
    db = _db(
        model=_deployed_model(),
        live_set=_live_set(DRAFT_MEMBERS),
        version=_version([_snapshot_row(DEPLOYED_MEMBERS)]),
    )
    resp = await _preview(client, db, query="?deployed_only=true")

    assert resp.status_code == 200
    assert _captions(resp.json()) == DEPLOYED_MEMBERS
    assert resp.json()["total_count"] == len(DEPLOYED_MEMBERS)
    # The draft's two extra regions must not have reached the cell.
    assert "East" not in _captions(resp.json())


@pytest.mark.asyncio
async def test_preview_refuses_a_version_change_between_surface_binding_and_membership(client):  # noqa: F811
    db = _db(model=_deployed_model(), live_set=_live_set(), version=_version([_snapshot_row()]))
    surface = {
        "model_id": str(TEST_MODEL_ID), "deployed_version_id": str(VERSION_ID),
        "persona_id": None, "fact_group_id": None, "targets": [], "measures": [],
        "dimensions": [], "hierarchies": [], "columns": [], "user_defined_attributes": [],
    }
    with patch("src.api._field_surface._get_router_surface", AsyncMock(return_value=surface)):
        query = f"?deployed_only=true&expected_deployed_version_id={VERSION_ID}"
        current = await _preview(client, db, query=query)
        assert current.status_code == 200, current.text
        assert _captions(current.json()) == DEPLOYED_MEMBERS
        stale = await _preview(client, db, query=f"?deployed_only=true&expected_deployed_version_id={uuid.uuid4()}")
        assert stale.status_code == 409, stale.text
        surface["deployed_version_id"] = str(uuid.uuid4())
        changed = await _preview(client, db, query=f"?deployed_only=true&expected_deployed_version_id={surface['deployed_version_id']}")
        assert changed.status_code == 409, changed.text


@pytest.mark.asyncio
async def test_builder_preview_without_the_flag_still_shows_the_draft(client):  # noqa: F811
    """Authoring must keep working: the model builder previews what it edits."""
    db = _db(
        model=_deployed_model(),
        live_set=_live_set(DRAFT_MEMBERS),
        version=_version([_snapshot_row(DEPLOYED_MEMBERS)]),
    )
    resp = await _preview(client, db, query="")

    assert resp.status_code == 200
    assert _captions(resp.json()) == DRAFT_MEMBERS


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["", "?deployed_only=false", "?deployed_only=true"])
async def test_viewer_cannot_opt_into_live_definition(client, flag):  # noqa: F811
    db = _db(
        model=_deployed_model(),
        live_set=_live_set(DRAFT_MEMBERS),
        version=_version([_snapshot_row(DEPLOYED_MEMBERS)]),
    )
    resp = await _preview(client, db, query=flag, is_modeler=False)

    assert resp.status_code == 200
    assert _captions(resp.json()) == DEPLOYED_MEMBERS


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["", "?deployed_only=false", "?deployed_only=true"])
async def test_draft_list_is_withheld_from_viewer_for_every_flag(client, flag):  # noqa: F811
    """Certifying a draft takes effect in consumption preview after deploy."""
    db = _db(
        model=_deployed_model(),
        live_set=_live_set(DRAFT_MEMBERS),
        version=_version([_snapshot_row(certification_status="draft")]),
    )
    resp = await _preview(client, db, query=flag, is_modeler=False)

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_set_created_since_last_deploy_is_withheld_from_consumers(client):  # noqa: F811
    """No deployed definition exists for it, so there is nothing to serve."""
    db = _db(
        model=_deployed_model(),
        live_set=_live_set(DRAFT_MEMBERS),
        version=_version([_snapshot_row(DEPLOYED_MEMBERS, set_id=uuid.uuid4())]),
    )
    resp = await _preview(client, db, query="?deployed_only=true")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_undeployed_model_serves_no_members_to_consumers(client):  # noqa: F811
    db = _db(
        model=make_model(),  # deployed_version_id is None
        live_set=_live_set(DRAFT_MEMBERS),
        version=None,
    )
    resp = await _preview(client, db, query="?deployed_only=true")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_invalid_deployed_snapshot_fails_closed_with_409(client):  # noqa: F811
    """Never fall back to the live row — that fallback IS the leak (Bug-8384)."""
    empty_version = types.SimpleNamespace(
        id=VERSION_ID,
        model_id=TEST_MODEL_ID,
        snapshot_json={"schema_version": 1},
    )
    db = _db(
        model=_deployed_model(),
        live_set=_live_set(DRAFT_MEMBERS),
        version=empty_version,
    )
    resp = await _preview(client, db, query="?deployed_only=true")

    assert resp.status_code == 409
    assert "DEPLOYED_SNAPSHOT_INVALID" in resp.json()["detail"]


async def _refuse_probe(*, model_id, sql, persona_id, bearer, **_scope):
    """The persona gate refuses a probe projecting a dimension it excludes."""
    return False


@pytest.mark.asyncio
async def test_deployed_preview_keeps_persona_scoping(client):  # noqa: F811
    """The persona gate judges the SERVED definition, not the draft.

    The persona cannot see Region, so the set is withheld even though it is
    published. Pinning must not open a hole in the persona gate.
    """
    from .conftest import routed_execute

    dim_id = uuid.uuid4()
    db = _db(
        model=_deployed_model(),
        live_set=_live_set(DRAFT_MEMBERS),
        version=_version([_snapshot_row(DEPLOYED_MEMBERS)]),
    )
    db.execute = AsyncMock(
        side_effect=routed_execute(
            dimensions=[("Region",)],
        )
    )
    persona = types.SimpleNamespace(
        id=uuid.uuid4(),
        included_dimension_ids=[str(uuid.uuid4())],  # Region NOT included
        included_measure_ids=None,
    )
    with (
        patch("src.api.named_sets.get_tenant_db", async_gen_from(db)),
        patch(
            "src.api.named_sets.resolve_effective_persona",
            new=AsyncMock(return_value=persona),
        ),
        # Bug-9877: the persona verdict is the query-router bind. Stub the hop
        # with the refusal the real gate returns for a dimension outside the
        # allow-list.
        patch(
            "src.api.named_set_visibility.probe_binds",
            new=_refuse_probe,
        ),
    ):
        resp = await client.post(f"{PREFIX}/{NS_ID}/preview?deployed_only=true")

    assert resp.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("calculated", [False, True])
@pytest.mark.parametrize("kind", ["number", "jsonb"])
async def test_worksheet_returns_complete_published_references_for_sql_lists(client, calculated, kind):
    values = ["1.25000000000000000001", "9007199254740993", *map(str, range(99))]
    if kind == "jsonb":
        values = [json.dumps(v) for v in (7, "7", '"7"', {"x": [7]}, None)]
    row = _snapshot_row(values)
    row.update(list_type="sql_fixed", expression="")
    if calculated:
        sql = "SELECT Region FROM Sales"
        row["builder_definition"] = {"type": "sql_query", "query": sql, "saved_query": sql}
    list_type = "string" if kind == "jsonb" else "number"
    row["builder_definition"]["data_type"] = list_type
    db = _db(model=_deployed_model(), live_set=_live_set(), version=_version([row]))
    # A calculated list keeps SQL NULL as its own member.
    members = [*values, None] if calculated and kind == "jsonb" else values
    refs = [f"ref-{i}" for i in range(len(members))]

    async def render(path, bearer, payload):
        assert path == "report-set/members"
        assert payload["deployed_version_id"] == str(VERSION_ID)
        assert payload["dimension"] == "Region" and payload["list_type"] == list_type
        assert payload["values"] == members
        return httpx.Response(200, request=httpx.Request("POST", path), json={"member_refs": refs})

    rows = ",".join('{"Region":' + value + '}' for value in values)
    content = '{"rows":[' + rows + ']}'
    if kind == "jsonb":
        content = json.dumps({"column_types": {"Region": "jsonb"},
                              "rows": [{"Region": v} for v in [*values, None]]})
    with (
        patch("src.api.named_sets.gateway_post", render),
        patch("src.api.named_sets.saved_query_persona_relations", AsyncMock(return_value=set())),
        patch("src.api.named_sets.httpx.AsyncClient") as router,
    ):
        router.return_value.__aenter__.return_value.post = AsyncMock(
            return_value=httpx.Response(200, content=content),
        )
        query = "?deployed_only=true&worksheet_dimension=Region"
        response = await _preview(client, db, query=query, is_modeler=False)
        assert response.status_code == 200, response.text
        result = response.json()
        assert not result["truncated"] and not result["warnings"], result
        assert [item["member_ref"] for item in result["items"]] == refs
        if calculated and kind == "jsonb":
            router.return_value.__aenter__.return_value.post.return_value = httpx.Response(
                200, json={"column_types": {"Region": "jsonb"}, "rows": [{"Region": 7}]},
            )
            invalid = (await _preview(client, db, query=query, is_modeler=False)).json()
            assert invalid["warnings"] and not invalid["items"]
            return
        if not calculated and kind == "number":
            await _check_gateway_access(client, db, query)
        refs.pop()
        refused = (await _preview(client, db, query=query, is_modeler=False)).json()
        assert refused["warnings"] and not refused["items"]


async def _check_gateway_access(client, db, query):
    def refusal(status):
        return httpx.Response(status, request=httpx.Request("POST", "/report-set/members"),
                              json={"detail": "private.field"})

    with patch("src.api.named_sets.gateway_post", AsyncMock(side_effect=[
        refusal(401), refusal(403), refusal(503),
    ])):
        expired = await _preview(client, db, query=query, is_modeler=False)
        assert expired.status_code == 401
        assert expired.headers["WWW-Authenticate"] == "Bearer"
        assert expired.json() == {"detail": "Invalid or expired token"}
        for warning in (named_sets._REPORT_SET_DENIED, named_sets._QUERY_SERVICE_UNAVAILABLE):
            response = await _preview(client, db, query=query, is_modeler=False)
            assert response.status_code == 200
            assert response.json()["warnings"] == [warning] and not response.json()["items"]


@pytest.mark.asyncio
async def test_report_set_resolves_published_name_and_propagates_gateway_refusal(client):
    row = _snapshot_row()
    row.update(list_type="advanced_mdx", expression="[Region].[Region].Members", builder_definition=None)
    db = _db(model=_deployed_model(), live_set=_live_set(), version=_version([row]))

    async def resolve(path, bearer, payload):
        assert path == "report-set/members"
        assert payload["name"] == row["name"]
        assert payload["deployed_version_id"] == str(VERSION_ID)
        raise httpx.ConnectError("offline")

    with patch("src.api.named_sets.gateway_post", resolve):
        response = await _preview(client, db, query="?deployed_only=true&report_set=true", is_modeler=False)
    assert response.status_code == 200, response.text
    assert response.json()["warnings"] == [named_sets._REPORT_SET_FAILED]
    assert not response.json()["items"]

    def answer(status, body):
        return httpx.Response(status, request=httpx.Request("POST", "/report-set/members"), json=body)

    await _check_gateway_access(client, db, "?deployed_only=true&report_set=true")
    detail = "The zone filter cannot represent this member identity exactly."
    refusals = [
        (answer(422, {"detail": detail}), detail),
        (answer(502, {"detail": "The list could not be evaluated."}), named_sets._REPORT_SET_FAILED),
        (answer(429, {"detail": "Too many queries."}), named_sets._QUERY_SERVICE_UNAVAILABLE),
        (answer(200, {"bind_dimension": "Region", "total_count": 2, "items": [{"key": "7"}]}),
         named_sets._REPORT_SET_INCOMPLETE),
    ]
    gateway = AsyncMock(side_effect=[response for response, _ in refusals] + [
        answer(200, {
            "bind_dimension": "Region", "total_count": 4,
            "items": [{"key": "7"}, {"key": '"7"'}, {"key": True}, {"key": False}],
        }),
    ])
    with patch("src.api.named_sets.gateway_post", gateway):
        query = "?deployed_only=true&report_set=true"
        for _, warning in refusals:
            refusal = (await _preview(client, db, query=query, is_modeler=False)).json()
            assert refusal["warnings"] == [warning] and not refusal["items"]
        resolved = (await _preview(client, db, query=query, is_modeler=False)).json()
        assert resolved["bind_dimension"] == "Region"
        assert [item["key"] for item in resolved["items"]] == ["7", '"7"', True, False]
