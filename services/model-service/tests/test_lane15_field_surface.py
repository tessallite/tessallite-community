"""Lane 15.3: persona list membership comes only from the router star bind."""

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

from src.api._field_surface import bound_field_ids, bound_field_surface, require_target_surface

pytestmark = [pytest.mark.unit, pytest.mark.real_field_surface]


@pytest.mark.asyncio
async def test_bound_ids_use_the_caller_persona():
    model_id, persona_id, kept = uuid4(), uuid4(), uuid4()
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(200, json={
            "measures": [str(kept)], "dimensions": [], "hierarchies": [],
            "measure_names": ["revenue"], "dimension_names": [],
        })

    transport = httpx.MockTransport(respond)
    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    with patch("src.api._field_surface.httpx.AsyncClient", client):
        ids = await bound_field_ids(
            str(model_id), SimpleNamespace(raw_token="caller-jwt"),
            persona_id=str(persona_id), family="measures",
        )

    assert ids == {kept}
    assert len(seen) == 1
    assert seen[0].url.path == f"/api/v1/models/{model_id}/field-surface"
    assert seen[0].url.params["persona_id"] == str(persona_id)
    assert seen[0].headers["authorization"] == "Bearer caller-jwt"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected", [(403, 403), (503, 503)])
async def test_router_refusal_never_becomes_an_unfiltered_list(status, expected):
    transport = httpx.MockTransport(lambda _request: httpx.Response(status))
    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    with patch("src.api._field_surface.httpx.AsyncClient", client):
        with pytest.raises(HTTPException) as exc:
            await bound_field_ids(
                str(uuid4()), SimpleNamespace(raw_token="jwt"),
                persona_id=str(uuid4()), family="dimensions",
            )
    assert exc.value.status_code == expected


@pytest.mark.asyncio
async def test_surface_bridge_preserves_home_foreign_groups_and_version():
    model, version, persona, group, foreign, fg = [str(uuid4()) for _ in range(6)]
    payload = {"model_id": model, "deployed_version_id": version, "persona_id": persona,
               "fact_group_id": group, "measures": [], "dimensions": [], "hierarchies": [],
               "columns": [], "user_defined_attributes": [], "targets": [],
               "filter_dimensions": [str(uuid4())], "composite_operand_models": {str(uuid4()): [foreign]}}
    seen = []
    def respond(request):
        seen.append(request)
        return httpx.Response(200, json=payload)
    real_client = httpx.AsyncClient
    def client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(respond))
    with patch("src.api._field_surface.httpx.AsyncClient", client):
        result = await bound_field_surface(model, SimpleNamespace(raw_token="test-jwt"),
            persona_id=persona, fact_group_id=group, model_fact_groups=[f"{foreign}:{fg}"],
            model_personas=[f"{foreign}:{persona}"], expected_deployed_version_id=version,
            include_composite_operands=True)
    assert require_target_surface(result, model_id=model, version_id=version) == payload
    assert dict(seen[0].url.params) == {"persona_id": persona,
        "fact_group_id": group, "model_fact_group": f"{foreign}:{fg}",
        "model_persona": f"{foreign}:{persona}", "expected_deployed_version_id": version,
        "include_composite_operands": "true"}
    with pytest.raises(HTTPException) as stale:
        require_target_surface(result, model_id=model, version_id=str(uuid4()))
    assert stale.value.status_code == 409
    for corrupt in ({**result, "targets": None}, {**result, "deployed_version_id": None},
                    {**result, "model_id": str(uuid4())}, {**result, "columns": None},
                    {**result, "filter_dimensions": None}, {**result, "filter_dimensions": ["caption"]},
                    {**result, "composite_operand_models": {str(uuid4()): ["caption"]}}):
        with pytest.raises(HTTPException) as invalid:
            require_target_surface(corrupt, model_id=model)
        assert invalid.value.status_code == 503


@pytest.mark.asyncio
async def test_requested_bridge_context_is_owner_validated_and_never_inspects_targets():
    from src.api._field_surface import requested_query_scope
    model, version, persona, group, foreign, fg = [uuid4() for _ in range(6)]
    payload = {"model_id": str(model), "deployed_version_id": str(version), "persona_id": str(persona),
        "fact_group_id": str(group), "measures": [], "dimensions": [], "hierarchies": [],
        "columns": [], "user_defined_attributes": [], "targets": []}
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=payload)
    real_client = httpx.AsyncClient
    def client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(respond))
    with patch("src.api._field_surface.httpx.AsyncClient", client):
        context = await requested_query_scope(model, persona, group, [f"{foreign}:{persona}"],
            [f"{foreign}:{fg}"], version, SimpleNamespace(raw_token="caller"))
    assert context["fact_group_id"] == str(group)
    assert context["model_fact_groups"] == {str(foreign): str(fg)}
    assert context["model_personas"] == {str(foreign): str(persona)}
    assert calls[0].url.params.get("include_target_availability") is None
    assert calls[0].url.params["expected_deployed_version_id"] == str(version)
    assert calls[0].headers["authorization"] == "Bearer caller"
    transport = httpx.MockTransport(lambda _req: httpx.Response(422))
    def refused_client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=transport)
    with patch("src.api._field_surface.httpx.AsyncClient", refused_client):
        with pytest.raises(HTTPException) as refused:
            await requested_query_scope(model, None, group, None, None, version, SimpleNamespace(raw_token="caller"))
    assert refused.value.status_code == 422
