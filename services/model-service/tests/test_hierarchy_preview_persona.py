"""Bug-5424: the hierarchy preview is scoped to the caller's persona.

1. ``persona_id`` is accepted by the preview endpoint.
2. A persona that excludes the hierarchy gets a 404.
3. Levels whose key attribute the persona excludes are filtered out.
4. Calling without ``persona_id`` still works.

Bug-9895 changed WHERE the persona's row- and column-level decisions are made,
not whether they are made. The endpoint no longer compiles a row-security
predicate and splices it into a physical-table scan; every statement is routed
through the query-router ``/execute`` path with the caller's bearer and the
resolved persona, so the router applies the allow-list, the persona default
filters, CLS and RLS to the model query itself. The two tests that asserted the
splice (``..._injects_rls_predicate_into_sql``,
``..._skips_rls_when_persona_bypasses``) are superseded by that decision and are
replaced here by the contract that survives it: the persona reaches the router,
and nothing row-security-shaped is built locally. ``bypass_row_security`` is the
router's decision now and is covered by the query-router suite.
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest

from src.api import hierarchies as hier_mod

from ._hierarchy_preview_harness import (
    Routed,
    entered,
    get_preview,
    make_levels,
    make_persona,
    preview_patches,
)
from .conftest import TEST_MODEL_ID, async_gen_from, make_mock_db, make_model

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_preview_accepts_persona_id_parameter(client):
    """GET .../preview?persona_id=... is accepted and returns 200."""
    hierarchy_id = uuid.uuid4()
    persona = make_persona()
    routed = Routed(rows_for=lambda sql: [{"country_code": "GB"}])
    patches = preview_patches(
        routed=routed, persona=persona, levels=make_levels(),
        hierarchy_id=hierarchy_id,
    )
    with entered(patches):
        resp = await get_preview(
            client, hierarchy_id, f"sample_size=10&persona_id={persona.id}",
        )

    assert resp.status_code == 200
    assert resp.json()["hierarchy_id"] == str(hierarchy_id)


@pytest.mark.asyncio
async def test_preview_forwards_the_persona_to_the_router(client):
    """Bug-9895: the persona the endpoint resolved for its METADATA decisions is
    the persona the router applies to the DATA. If these two diverged, a level
    the preview shows could be filled with another persona's rows."""
    hierarchy_id = uuid.uuid4()
    persona = make_persona()
    routed = Routed(rows_for=lambda sql: [{"country_code": "GB"}])
    patches = preview_patches(
        routed=routed, persona=persona, levels=make_levels(),
        hierarchy_id=hierarchy_id,
    )
    with entered(patches):
        resp = await get_preview(
            client, hierarchy_id, f"sample_size=10&persona_id={persona.id}",
        )

    assert resp.status_code == 200
    assert routed.calls
    assert {c["persona_id"] for c in routed.calls} == {str(persona.id)}


@pytest.mark.asyncio
async def test_preview_builds_no_row_security_predicate_of_its_own(client):
    """Bug-9895 / audit row A37: the endpoint must not compile or splice a
    row-security predicate. Row security is injected into the model query by the
    router, which is the only place that can prove it covers every scan."""
    assert not hasattr(hier_mod, "compile_row_security")
    assert not hasattr(hier_mod, "RowSecurityCompileError")

    hierarchy_id = uuid.uuid4()
    routed = Routed(rows_for=lambda sql: [{"country_code": "GB"}])
    patches = preview_patches(
        routed=routed, persona=make_persona(), levels=make_levels(),
        hierarchy_id=hierarchy_id,
    )
    with entered(patches):
        resp = await get_preview(client, hierarchy_id, "sample_size=10")

    assert resp.status_code == 200
    for sql in routed.sqls:
        assert " AND (" not in sql, sql


@pytest.mark.asyncio
async def test_f007_16_preview_row_security_error_is_422_not_500(client):
    """F-007-16 / Bug-9021: a misconfigured row-security rule fails closed with
    the typed 422. The router raises it now (Bug-9895); the endpoint must pass
    it through rather than degrade it to an empty 200."""
    from fastapi import HTTPException

    hierarchy_id = uuid.uuid4()

    async def _raise(model_id, sql, bearer, *, persona_id=None, timeout_s=60.0, caption_columns=None):
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    "A row-level security rule on this model is misconfigured "
                    "and could not be compiled."
                ),
                "error_type": "row_security_misconfigured",
            },
        )

    patches = preview_patches(
        routed=_raise, persona=make_persona(), levels=make_levels(),
        hierarchy_id=hierarchy_id,
    )
    with entered(patches):
        resp = await get_preview(client, hierarchy_id, "sample_size=10")

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["error_type"] == "row_security_misconfigured"
    assert "dimension_in" not in str(detail)


@pytest.mark.asyncio
async def test_preview_returns_404_when_persona_excludes_hierarchy(client):
    """If the query router does not bind the requested hierarchy for the
    persona, the preview endpoint must return 404."""
    from .conftest import bound_catalogue

    hierarchy_id = uuid.uuid4()
    persona = make_persona()
    db = make_mock_db()
    db.get = AsyncMock(return_value=make_model())
    with (
        patch("src.api.hierarchies.get_tenant_db", async_gen_from(db)),
        bound_catalogue("hierarchies", [{"id": str(hierarchy_id)}], [], persona_id=persona.id),
    ):
        resp = await get_preview(client, hierarchy_id, f"sample_size=10&persona_id={persona.id}")

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_preview_without_persona_id_works_as_before(client):
    """Calling preview without persona_id still works; the router resolves the
    caller's own persona."""
    hierarchy_id = uuid.uuid4()
    routed = Routed(rows_for=lambda sql: [{"country_code": "GB"}])
    patches = preview_patches(
        routed=routed, persona=None, levels=make_levels(),
        hierarchy_id=hierarchy_id,
    )
    with entered(patches):
        resp = await get_preview(client, hierarchy_id, "sample_size=10")

    assert resp.status_code == 200
    assert resp.json()["hierarchy_id"] == str(hierarchy_id)
    assert {c["persona_id"] for c in routed.calls} == {None}


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False])
async def test_scoped_hierarchy_preview_consumes_verdict_and_forwards_every_member_count_leg(client, monkeypatch, available):
    import json
    import httpx
    from datetime import datetime, timezone
    from src.deployed_metadata import DeployedFamily

    hierarchy_id, group_id, version_id, foreign_id = [uuid.uuid4() for _ in range(4)]
    persona = make_persona()
    surface = {"model_id": str(TEST_MODEL_ID), "deployed_version_id": str(version_id),
        "persona_id": str(persona.id), "fact_group_id": str(group_id),
        "hierarchies": [str(hierarchy_id)] if available else [],
        "measures": [], "dimensions": [], "columns": [], "user_defined_attributes": [], "targets": []}
    requests = []
    def owner(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=surface)
        return httpx.Response(200, json={
            "executed_deployed_version_id": str(version_id),
            "rows": [{"country_code": "GB", "city_name": "London", "channel_name": "Online", "__member_caption": "London"}],
        })
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(owner), **kw))
    levels = make_levels()
    published = {
        "id": str(hierarchy_id), "model_id": str(TEST_MODEL_ID), "name": "Geography",
        "levels": [{"hierarchy_id": str(hierarchy_id), **vars(lvl)} for lvl in levels],
    }
    snapshot = {
        "hierarchies": [published],
        "dimensions": [
            {"id": str(uuid.uuid4()), "name": name, "source_column_id": str(lvl.key_attribute_id)}
            for lvl, name in zip(levels, ("country_code", "city_name", "channel_name"))
        ],
    }
    surface["dimensions"] = [dimension["id"] for dimension in snapshot["dimensions"]]
    family = DeployedFamily(
        rows={str(hierarchy_id): published}, snapshot=snapshot,
        published_at=datetime.now(timezone.utc), deployed_version_id=str(version_id),
    )
    monkeypatch.setattr("src.api._field_surface.deployed_family", AsyncMock(return_value=family))
    patches = [
        p for p in preview_patches(routed=Routed(), persona=persona, levels=levels, hierarchy_id=hierarchy_id)
        if p.attribute not in {"_execute_via_router", "catalogue_surface"}
    ]
    with entered(patches):
        response = await get_preview(client, hierarchy_id,
            f"sample_size=10&expand_level=1&parent_key=GB&include_level_counts=true&persona_id={persona.id}"
            f"&fact_group_id={group_id}&expected_deployed_version_id={version_id}"
            f"&model_fact_group={foreign_id}:{group_id}&model_persona={foreign_id}:{persona.id}")
    assert response.status_code == (200 if available else 404)
    executions = [r for r in requests if r.method == "POST"]
    if not available:
        assert executions == []
        return
    assert response.json()["members"][0]["key_value"] == "London"
    assert response.json()["members"][0]["parent_key"] == "GB"
    assert executions
    for request in executions:
        body = json.loads(request.content)
        assert request.url.path.endswith("/execute")
        assert request.headers["authorization"] == "Bearer test-token"
        assert body["model_id"] == str(TEST_MODEL_ID) and body["persona_id"] == str(persona.id)
        assert body["fact_group_id"] == str(group_id)
        assert body["model_fact_groups"] == {str(foreign_id): str(group_id)}
        assert body["model_personas"] == {str(foreign_id): str(persona.id)}
        assert "_field_surface" not in body
