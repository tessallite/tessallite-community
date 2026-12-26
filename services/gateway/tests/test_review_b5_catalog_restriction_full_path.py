"""Deep-review B5 / Bug-9853: catalog compatibility through the FULL Discover
path (row builder -> restriction -> XML), not the helper alone.

A saved workbook echoes back whichever catalog spelling it was created with:
the canonical qualified name (Bug-9825), the legacy bare slug, or the legacy
``<slug>_<persona>`` form. All must resolve to the one canonical row.
"""

import re

import pytest

from src.dax.mdschema import build_discover_response

MODELS = [{
    "id": "m1", "slug": "modely", "display_name": "Model Y",
    "tenant_slug": "acme-demo", "project_slug": "project1",
    "personas": [{"slug": "technical", "name": "Technical"}],
}]
CANONICAL = "acme-demo__project1__modely"
CANONICAL_PERSONA = "acme-demo__project1__modely__technical"


def _catalog_names(rowset: str, connection_catalog: str, restriction: dict) -> list[str]:
    xml = build_discover_response(
        rowset, connection_catalog, "m1", [], [],
        properties={"SspropInitAppName": "Microsoft Office Excel"},
        restrictions=restriction, tenant_models=MODELS,
    )
    return re.findall(r"<CATALOG_NAME>([^<]*)</CATALOG_NAME>", xml)


@pytest.mark.parametrize("rowset", ["MDSCHEMA_CATALOGS", "DBSCHEMA_CATALOGS"])
@pytest.mark.parametrize("spelling,expected", [
    ("modely", [CANONICAL]),
    (CANONICAL, [CANONICAL]),
    ("modely_technical", [CANONICAL_PERSONA]),
    (CANONICAL_PERSONA, [CANONICAL_PERSONA]),
    ("nope", []),
])
def test_every_catalog_spelling_resolves_to_its_canonical_row(rowset, spelling, expected):
    assert _catalog_names(rowset, spelling, {"CATALOG_NAME": [spelling]}) == expected
    # The connection's own catalog with no restriction behaves the same.
    assert _catalog_names(rowset, spelling, {}) == expected


@pytest.mark.parametrize("rowset", ["MDSCHEMA_CATALOGS", "DBSCHEMA_CATALOGS"])
def test_empty_listing_withdraws_catalogue_but_outage_keeps_session_identity(rowset):
    """Bug-13356: an empty live owner list cannot advertise a revoked catalogue."""
    def names(tenant_models):
        xml = build_discover_response(
            rowset, CANONICAL, "m1", [], [],
            restrictions={"CATALOG_NAME": [CANONICAL]},
            tenant_models=tenant_models,
        )
        return re.findall(r"<CATALOG_NAME>([^<]*)</CATALOG_NAME>", xml)

    assert names([]) == []
    assert names(None) == [CANONICAL]


def test_cubes_agree_with_the_catalog_identity_the_client_connected_with():
    xml = build_discover_response(
        "MDSCHEMA_CUBES", CANONICAL, "m1", [], [],
        properties={"SspropInitAppName": "Microsoft Office Excel"},
        restrictions={"CATALOG_NAME": [CANONICAL], "CUBE_NAME": [CANONICAL]},
        tenant_models=MODELS,
    )
    assert re.findall(r"<CUBE_NAME>([^<]*)</CUBE_NAME>", xml) == [CANONICAL]


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog,catalog_filter", [
    (CANONICAL, ""), (CANONICAL, CANONICAL),
    (CANONICAL, "acme-demo__project1__other"), ("", ""),
])
@pytest.mark.parametrize("rowset", ["MDSCHEMA_CUBES", "MDSCHEMA_CATALOGS", "DBSCHEMA_CATALOGS"])
async def test_connected_cube_discovery_does_not_load_other_catalogues(
    monkeypatch, catalog, catalog_filter, rowset,
):
    """Bug-12978: connected discovery must not depend on unrelated model views."""
    from xml.etree import ElementTree as ET

    from src.dax import xmla_server

    models = [
        {**MODELS[0], "project_id": "project1"},
        {**MODELS[0], "id": "m2", "slug": "other", "project_id": "project1"},
    ]
    asked = []

    async def resolve(*_args, **_kwargs):
        return ("m1", "project1", None, None) if catalog else (None, "", None, None)

    async def metadata(*_args, **_kwargs):
        return [], [], []

    async def listing(*_args, **_kwargs):
        return [dict(model) for model in models]

    async def personas(model_id, *_args, **_kwargs):
        asked.append(("personas", model_id))
        return []

    async def views(model_id, *_args, **_kwargs):
        asked.append(("views", model_id))
        return {}

    monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", listing)
    monkeypatch.setattr(xmla_server, "list_models_for_tenant", listing)
    monkeypatch.setattr(xmla_server, "get_model_personas", personas)
    monkeypatch.setattr(xmla_server, "get_model_fact_group_views", views)
    method = ET.fromstring(f'''<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>{rowset}</RequestType>
      <Restrictions><RestrictionList><CATALOG_NAME>{catalog_filter}</CATALOG_NAME></RestrictionList></Restrictions>
      <Properties><PropertyList><Catalog>{catalog}</Catalog></PropertyList></Properties>
    </Discover>''')
    response = await xmla_server._handle_discover(method, "acme-demo", "jwt")

    assert response.status_code == 200
    field = "CUBE_NAME" if rowset == "MDSCHEMA_CUBES" else "CATALOG_NAME"
    names = re.findall(fr"<{field}>([^<]*)</{field}>", response.body.decode())
    other = "acme-demo__project1__other"
    different = bool(catalog_filter and catalog_filter != catalog)
    expected_names = ([CANONICAL] if catalog else [CANONICAL, other])
    if different:
        expected_names = [] if rowset == "MDSCHEMA_CUBES" else [other]
    assert names == expected_names
    expected = set() if rowset == "MDSCHEMA_CUBES" else {("personas", "m1"), ("views", "m1")}
    assert set(asked) == (expected if catalog and (not different or rowset == "MDSCHEMA_CUBES") else {
        ("personas", "m1"), ("personas", "m2"), ("views", "m1"), ("views", "m2"),
    })
