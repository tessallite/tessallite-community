"""One term -> its deployed, persona-visible definition (ported from the
question-shapes branch; the agent relays this text)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api.definition_resolve import DefinitionResolveRequest, resolve_definition
from src.api import kpis as kpi_api

PROJECT_ID, MODEL_ID = uuid4(), uuid4()


async def _resolve(body):
    user = SimpleNamespace(tenant_id="t", model_scope=None, project_scope=None)
    with patch("src.api.definition_resolve.enforce_model_scope"):
        return await resolve_definition(PROJECT_ID, MODEL_ID, body, current_user=user, _=None)


def _catalogue(measures=(), dimensions=(), kpis=()):
    return (
        patch("src.api.definition_resolve.list_measures", autospec=True, return_value=list(measures)),
        patch("src.api.definition_resolve.list_dimensions", autospec=True, return_value=list(dimensions)),
        patch("src.api.definition_resolve.list_kpis", autospec=True, return_value=list(kpis)),
    )


def _surface(group, persona=None, measures=()):
    return {
        "model_id": str(MODEL_ID), "deployed_version_id": str(uuid4()),
        "persona_id": str(persona) if persona else None, "fact_group_id": str(group),
        "measures": [str(value) for value in measures], "dimensions": [],
        "hierarchies": [], "columns": [], "user_defined_attributes": [], "targets": [],
    }


@pytest.mark.asyncio
async def test_returns_the_deployed_persona_visible_definition():
    persona_id, definition_id = uuid4(), uuid4()
    measure = SimpleNamespace(id=definition_id, name="net_revenue",
                              effective_description="Revenue after approved returns and discounts.")
    m, d, k = _catalogue(measures=[measure])
    with m as measures, d, k as kpis:
        result = await _resolve(DefinitionResolveRequest(term="net_revenue", persona_id=persona_id))
    assert (result.decision, result.definition_id, result.definition_kind) == ("execute", definition_id, "measure")
    assert result.definition_text == measure.effective_description
    for listed in (measures, kpis):
        assert listed.await_args.kwargs["deployed_only"] is True
        assert listed.await_args.kwargs["persona_id"] == persona_id


@pytest.mark.asyncio
@pytest.mark.parametrize("catalogue, term", [
    ({}, "hidden_margin"),  # not visible to this persona
    ({"measures": [SimpleNamespace(id=uuid4(), name="x", effective_description="a")],
      "dimensions": [SimpleNamespace(id=uuid4(), name="x", effective_description="b")]}, "x"),  # ambiguous
    ({"measures": [SimpleNamespace(id=uuid4(), name="y", effective_description="  ")]}, "y"),  # no text
    ({}, "  "),
])
async def test_withholds_hidden_ambiguous_or_undefined_terms(catalogue, term):
    m, d, k = _catalogue(**catalogue)
    with m, d, k:
        result = await _resolve(DefinitionResolveRequest(term=term, persona_id=uuid4()))
    assert result.decision == "unavailable" and result.definition_text is None

@pytest.mark.asyncio
async def test_definition_uses_validated_group_scope_with_real_catalogue_signatures():
    home, foreign, persona, other_persona, other_group = [uuid4() for _ in range(5)]
    field = SimpleNamespace(id=uuid4(), name="revenue", effective_description="Governed revenue.")
    m, d, k = _catalogue(measures=[field])
    surface = AsyncMock(return_value=_surface(home, persona, [field.id]))
    with m as measures, d as dimensions, k as kpis, patch(
        "src.api._field_surface.bound_field_surface", surface,
    ):
        result = await _resolve(DefinitionResolveRequest(
            term="revenue", persona_id=persona, fact_group_id=home,
            model_personas={foreign: other_persona}, model_fact_groups={foreign: other_group},
        ))
    assert result.definition_text == "Governed revenue."
    forwarded = surface.await_args.kwargs
    assert forwarded["fact_group_id"] == str(home)
    assert forwarded["model_personas"] == [f"{foreign}:{other_persona}"]
    assert forwarded["model_fact_groups"] == [f"{foreign}:{other_group}"]
    for owner in (measures, dimensions, kpis):
        scope = owner.await_args.kwargs
        assert scope["persona_id"] == persona and scope["deployed_only"] is True
    for owner in (measures, dimensions):
        scope = owner.await_args.kwargs["query_scope"]
        assert scope["fact_group_id"] == str(home)
        assert scope["model_personas"] == {str(foreign): str(other_persona)}
        assert scope["model_fact_groups"] == {str(foreign): str(other_group)}
        assert scope["_field_surface"]["measures"] == [str(field.id)]


@pytest.mark.asyncio
async def test_definition_does_not_fallback_when_existing_owner_refuses_group():
    m, d, k = _catalogue()
    surface = AsyncMock(side_effect=HTTPException(422, "Requested group is unavailable"))
    with m as owner, d as dimensions, k as kpis, patch(
        "src.api._field_surface.bound_field_surface", surface,
    ):
        with pytest.raises(HTTPException) as refusal:
            await _resolve(DefinitionResolveRequest(term="revenue", fact_group_id=uuid4()))
    assert refusal.value.status_code == 422
    owner.assert_not_awaited()
    dimensions.assert_not_awaited()
    kpis.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [None, 403, 409])
async def test_definition_kpi_scope_is_active_and_restores_existing_context(status_code):
    group = uuid4()
    kpi = SimpleNamespace(id=uuid4(), name="revenue", description="Approved revenue.")
    m, d, k = _catalogue(kpis=[kpi])
    outer = {"existing": "outer caller context"}
    token = kpi_api._kpi_query_scope.set(outer)

    async def scoped_kpis(**_kwargs):
        assert kpi_api._kpi_history_actor.get() is _kwargs["current_user"]
        assert _kwargs["exact_name"] == kpi.name
        assert kpi_api._kpi_query_scope.get()["fact_group_id"] == str(group)
        if status_code is not None:
            raise HTTPException(status_code, "KPI scope refused")
        return [kpi]

    try:
        with m, d, k as owner, patch(
            "src.api._field_surface.bound_field_surface",
            AsyncMock(return_value=_surface(group)),
        ):
            owner.side_effect = scoped_kpis
            if status_code is not None:
                with pytest.raises(HTTPException) as failure:
                    await _resolve(DefinitionResolveRequest(term="revenue", fact_group_id=group))
                assert failure.value.status_code == status_code
            else:
                result = await _resolve(DefinitionResolveRequest(term="revenue", fact_group_id=group))
                assert (result.definition_kind, result.definition_text) == ("kpi", kpi.description)
        assert kpi_api._kpi_query_scope.get() is outer
    finally:
        kpi_api._kpi_query_scope.reset(token)
