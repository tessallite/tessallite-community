"""Bug-9855 / Bug-13223: JDBC base metadata consumes the persona owner verdict."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src import router_client

MODEL = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
PERSONA = "cccccccc-cccc-cccc-cccc-cccccccccccc"
PERSONA2 = "dddddddd-dddd-dddd-dddd-dddddddddddd"


def _patch(monkeypatch, personas, privileged):
    model = {
        "id": MODEL, "project_id": "p", "project_slug": "alpha",
        "slug": "sales", "deployed_version_id": None,
    }

    async def _list_models(tenant_slug, jwt_token):
        return [model]

    async def _measures(mid, *a, **kw):
        return [
            {"id": "m1", "name": "revenue", "default_agg": "sum", "is_hidden": False},
            {"id": "m2", "name": "cost", "default_agg": "sum", "is_hidden": False},
        ]

    async def _dimensions(mid, *a, **kw):
        return [
            {"id": "d1", "name": "region", "data_type": "text", "is_hidden": False},
            {"id": "d2", "name": "customer_email", "data_type": "text", "is_hidden": False},
        ]

    async def _personas(mid, *a, **kw):
        return personas

    async def _snapshot(mid, *a, **kw):
        return {"columns": [], "tables": []}

    async def _kpis(mid, *a, **kw):
        return []

    async def _surface(mid, jwt_token, *, persona_id=None, deployed_version_id=None):
        if persona_id is None and not privileged and len(personas) > 1:
            raise RuntimeError("multiple personas require a selected catalogue")
        selected = next((p for p in personas if p["id"] == persona_id), None)
        measure_ids = set(selected.get("included_measure_ids") or []) if selected else set()
        dimension_ids = set(selected.get("included_dimension_ids") or []) if selected else set()
        return {
            "measures": measure_ids or {"m1", "m2"},
            "dimensions": dimension_ids or {"d1", "d2"},
            "hierarchies": set(),
        }

    monkeypatch.setattr(router_client, "list_all_models_for_tenant", _list_models)
    monkeypatch.setattr(router_client, "get_model_measures", _measures)
    monkeypatch.setattr(router_client, "get_model_dimensions", _dimensions)
    monkeypatch.setattr(router_client, "get_model_personas", _personas)
    monkeypatch.setattr(router_client, "get_model_snapshot", _snapshot)
    monkeypatch.setattr(router_client, "get_model_kpis", _kpis)
    monkeypatch.setattr(router_client, "get_model_field_surface", _surface)


def _viewer_persona(pid=PERSONA, slug="viewer"):
    return {
        "id": pid, "slug": slug, "name": slug.title(),
        "included_measure_ids": ["m1"], "included_dimension_ids": ["d1"],
        "includes_hidden_columns": False, "restricted_column_ids": [],
    }


async def _columns(monkeypatch, personas, privileged):
    _patch(monkeypatch, personas, privileged)
    result = await router_client.fetch_model_metadata(None, "acme", "jwt")
    table_columns, table_persona_id = result[1], result[5]
    return {n: {c["name"] for c in cols} for n, cols in table_columns.items()}, table_persona_id


@pytest.mark.asyncio
async def test_single_persona_viewer_base_relation_is_the_persona_view(monkeypatch):
    names, persona_ids = await _columns(monkeypatch, [{**_viewer_persona(), "applies_by_default": True, "automatic_selection_allowed": True}], privileged=False)
    assert names["sales"] == {"revenue", "region"}
    assert names["sales_viewer"] == {"revenue", "region"}
    assert persona_ids["sales"] == PERSONA


@pytest.mark.asyncio
async def test_privileged_caller_base_relation_stays_unrestricted(monkeypatch):
    names, persona_ids = await _columns(monkeypatch, [{**_viewer_persona(), "automatic_selection_allowed": True}], privileged=True)
    assert names["sales"] == {"revenue", "cost", "region", "customer_email"}
    assert persona_ids["sales"] is None


@pytest.mark.asyncio
async def test_multi_persona_viewer_base_relation_stays_unrestricted(monkeypatch):
    """Lane 15.2 replaces the broad Describe fallback: when the router
    refuses an ambiguous base persona, the base relation is absent while
    explicitly selected persona variants remain available.
    """
    names, persona_ids = await _columns(
        monkeypatch, [_viewer_persona(), _viewer_persona(PERSONA2, "finance")], privileged=False,
    )
    assert "sales" not in names
    assert names["sales_viewer"] == {"revenue", "region"}
    assert names["sales_finance"] == {"revenue", "region"}


@pytest.mark.asyncio
async def test_technical_holder_base_relation_is_the_technical_persona(monkeypatch):
    tech = {**_viewer_persona(PERSONA2, "technical"), "includes_hidden_columns": True,
            "included_measure_ids": [], "included_dimension_ids": [], "applies_by_default": True}
    names, persona_ids = await _columns(monkeypatch, [_viewer_persona(), tech], privileged=False)
    assert persona_ids["sales"] == PERSONA2


@pytest.mark.asyncio
async def test_modeller_base_relation_is_the_flagged_technical_persona(monkeypatch):
    """Persona decision 4: the model service flags the persona it applies by
    default (a Modeller's Technical persona). Describe follows that flag even
    for a privileged token, so it matches the columns execution serves."""
    tech = {**_viewer_persona(PERSONA2, "technical"), "includes_hidden_columns": True,
            "included_measure_ids": [], "included_dimension_ids": [],
            "applies_by_default": True}
    names, persona_ids = await _columns(monkeypatch, [_viewer_persona(), tech], privileged=True)
    assert persona_ids["sales"] == PERSONA2


@pytest.mark.asyncio
async def test_automatic_verdict_wins_over_a_single_hidden_persona(monkeypatch):
    """Bug-13223: neither persona count nor hidden-column metadata chooses a default."""
    persona = {**_viewer_persona(), "includes_hidden_columns": True,
               "automatic_selection_allowed": True}
    names, persona_ids = await _columns(monkeypatch, [persona], privileged=False)
    assert persona_ids["sales"] is None
    assert names["sales"] == {"revenue", "cost", "region", "customer_email"}


@pytest.mark.asyncio
async def test_empty_audience_still_requires_the_governed_field_surface(monkeypatch):
    """Bug-13223: missing persona metadata cannot substitute for an owner field verdict."""
    _patch(monkeypatch, [], False)

    async def unavailable(*args, **kwargs):
        raise RuntimeError("owner unavailable")

    monkeypatch.setattr(router_client, "get_model_field_surface", unavailable)
    with pytest.raises(router_client.ModelMetadataUnavailable):
        await router_client.fetch_model_metadata(None, "acme", "jwt")


@pytest.mark.asyncio
async def test_a_connection_that_names_a_persona_sees_only_that_persona(monkeypatch):
    """A user with several personas has no default; the one named at sign-in is it."""
    from src.jdbc import server as jdbc

    second = {**_viewer_persona(PERSONA2, "analyst"),
              "included_measure_ids": ["m2"], "included_dimension_ids": ["d2"]}
    _patch(monkeypatch, [_viewer_persona(), second], privileged=False)

    monkeypatch.setattr(jdbc, "list_all_models_for_tenant", router_client.list_all_models_for_tenant)
    server = jdbc.PGWireServer()
    server._tenant_slug, server._jwt_token, server._project_hint = "acme", "jwt", "alpha"
    server._model_id = "sales"
    assert await server._resolve_startup_model_hint() is True

    server._persona_hint = "finance"
    assert await server._resolve_startup_persona_hint() is False
    server._persona_hint = "Analyst"
    assert await server._resolve_startup_persona_hint() is True

    result = await router_client.fetch_model_metadata(
        server._model_id, "acme", "jwt", project_slug="alpha", persona_id=server._persona_id)
    assert set(result[0]) == {"sales", "sales_analyst"}
    assert {c["name"] for c in result[1]["sales"]} == {"cost", "customer_email"}
    assert set(result[5].values()) == {PERSONA2}
    # A table name the connection does not list keeps the persona too.
    assert server._resolve_model_id_and_variant("SELECT 1 FROM unknown")[2] == PERSONA2
