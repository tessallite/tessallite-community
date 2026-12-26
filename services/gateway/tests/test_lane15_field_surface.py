"""Lane 15: gateway consumes the router's bind verdict as an atomic catalogue."""

import httpx
import pytest
import json
from pathlib import Path
from xml.etree import ElementTree as ET

from src import router_client
from src.dax import mdschema, xmla_server
from src.dax.cube_model import build_cube_dimensions, date_level_names


def test_full_deployed_modely_shape_catalogue_counts():
    fixture = json.loads((Path(__file__).parent / "fixtures/lane15_modely_shape.json").read_text())
    hidden_sources = set(fixture["hidden_source_column_ids"])
    hierarchy_defs = [h for h in fixture["hierarchies"] if h.get("levels")]
    assert len(hierarchy_defs) == 8  # deployed dup-test has no levels
    for mode, raw_dimensions, expected_hierarchies, expected_levels in (
        ("admin", fixture["dimensions"], 110, 236),
        ("business", [
            d for d in fixture["dimensions"]
            if str(d.get("source_column_id")) not in hidden_sources
        ], 86, 188),
        ("technical", fixture["dimensions"], 110, 236),
    ):
        dims = build_cube_dimensions(raw_dimensions, hierarchy_defs)
        assert len(mdschema._rows_dimensions(mode, dims, {})) == 4
        assert len(mdschema._rows_hierarchies(mode, dims)) == expected_hierarchies
        assert len(mdschema._rows_levels(mode, dims, {})) == expected_levels


def test_modely_shape_keeps_hierarchies_and_structural_curation():
    """Use deployed modely names/levels; augment flags absent in this snapshot."""
    raw_dimensions = [
        {"id": "account", "name": "account_type", "is_hidden": False},
        # account_id is backed by a hidden source column in deployed modely.
        # A nontechnical bound surface omits it before XMLA row building.
        {"id": "hidden", "name": "account_id", "is_hidden": True},
        {"id": "invalid", "name": "invalid_modely_field", "is_invalid": True},
        {"id": "redundant", "name": "redundant_modely_field", "redundant_partner": True},
    ]
    hierarchy_defs = [
        {"id": "b27f36b7-4b12-4220-8dbd-610589ad88b4",
         "name": "Geography Channel", "levels": [
             {"name": "Country", "ordinal": 0},
             {"name": "City", "ordinal": 1},
             {"name": "Channel", "ordinal": 2},
         ]},
        {"id": "6d9d638c-d914-4eb5-a357-928fb941c772",
         "name": "business_date Calendar", "dimension_kind": "time", "levels": [
             {"name": "Year", "ordinal": 0},
             {"name": "Month", "ordinal": 1},
             {"name": "Day", "ordinal": 2},
         ]},
    ]
    dimensions = build_cube_dimensions(raw_dimensions, hierarchy_defs)
    hierarchy_names = {
        row["HIERARCHY_UNIQUE_NAME"] for row in
        mdschema._rows_hierarchies("modely", dimensions)
    }
    assert "[Hierarchies].[Geography Channel]" in hierarchy_names
    assert "[Time].[business_date Calendar]" in hierarchy_names
    assert "[Dimensions].[account_type]" in hierarchy_names
    assert "[Dimensions].[account_id]" not in hierarchy_names
    assert "[Dimensions].[invalid_modely_field]" not in hierarchy_names
    assert "[Dimensions].[redundant_modely_field]" not in hierarchy_names
    levels = {row["LEVEL_UNIQUE_NAME"] for row in mdschema._rows_levels("modely", dimensions, {})}
    assert "[Hierarchies].[Geography Channel].[Country]" in levels
    assert "[Time].[business_date Calendar].[Year]" in levels
    assert not any("invalid_modely_field" in name or "redundant_modely_field" in name for name in levels)
    measures = xmla_server._measures_from_field_surface(
        [
            {"id": "m1", "name": "transaction_count"},
            {"id": "m2", "name": "unique_customers", "is_hidden": True},
            {"id": "m3", "name": "invalid_modely_measure", "is_invalid": True},
            {"id": "m4", "name": "redundant_modely_measure", "redundant_partner": True},
        ],
        {"measures": {"m1", "m3"}, "catalogue_hidden_measures": {"m3"}},
    )
    measure_names = {row["MEASURE_UNIQUE_NAME"] for row in mdschema._rows_measures("modely", measures)}
    assert measure_names == {"[Measures].[transaction_count]"}


@pytest.mark.no_field_surface_stub
@pytest.mark.asyncio
async def test_field_surface_forwards_persona_and_measure_expression_request(monkeypatch):
    seen = {}

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get(self, url, *, headers, params):
            seen.update(url=url, params=params, authorized=headers.get("Authorization") == "Bearer token")
            request = httpx.Request("GET", url)
            return httpx.Response(200, json={
                "measures": ["m1"], "dimensions": ["d1"], "hierarchies": ["h1"],
                "measure_names": ["Sales"], "dimension_names": ["Region"],
                "hidden_measures": ["m1"], "hidden_dimensions": [],
                "catalogue_hidden_measures": ["m1"],
                "measure_expressions": {"m1": 'measure("base") * 2'},
            }, request=request)

    monkeypatch.setattr(router_client.httpx, "AsyncClient", Client)
    surface = await router_client.get_model_field_surface(
        "model", "token", persona_id="business", include_measure_expressions=True,
    )
    assert surface == {"measures": {"m1"}, "dimensions": {"d1"}, "hierarchies": {"h1"},
                       "field_names": {"Sales", "Region"},
                       "hidden_measures": {"m1"}, "hidden_dimensions": set(),
                       "catalogue_hidden_measures": {"m1"},
                       "measure_expressions": {"m1": 'measure("base") * 2'}}
    assert seen["url"].endswith("/api/v1/models/model/field-surface")
    assert seen["params"] == {
        "persona_id": "business", "include_measure_expressions": "true",
    }
    assert seen["authorized"] is True


@pytest.mark.no_field_surface_stub
@pytest.mark.asyncio
async def test_explicit_deployed_version_is_sent_and_checked(monkeypatch):
    seen = []

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get(self, url, *, headers, params):
            seen.append(dict(params))
            return httpx.Response(200, json={
                "measures": ["m1"], "dimensions": [], "hierarchies": [],
                "deployed_version_id": "v1", "hidden_measures": [], "hidden_dimensions": [],
            }, request=httpx.Request("GET", url))

    monkeypatch.setattr(router_client.httpx, "AsyncClient", Client)
    surface = await router_client.get_model_field_surface(
        "model", "token", deployed_version_id="v1",
    )
    assert surface["measures"] == {"m1"}
    assert seen[0]["expected_deployed_version_id"] == "v1"

    class StaleClient(Client):
        async def get(self, url, *, headers, params):
            seen.append(dict(params))
            return httpx.Response(200, json={
                "measures": ["stale"], "dimensions": [], "hierarchies": [],
                "deployed_version_id": "v0", "hidden_measures": [], "hidden_dimensions": [],
            }, request=httpx.Request("GET", url))

    router_client._field_surface_cache.clear()
    monkeypatch.setattr(router_client.httpx, "AsyncClient", StaleClient)
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await router_client.get_model_field_surface(
            "model", "token", deployed_version_id="v1",
        )
    assert exc.value.response.status_code == 409
    assert not router_client._field_surface_cache


@pytest.mark.no_field_surface_stub
@pytest.mark.asyncio
async def test_explicit_pin_conflicting_with_xmla_scope_is_rejected(monkeypatch):
    class Client:
        def __init__(self, **_kwargs):
            raise AssertionError("conflicting pins must be rejected before HTTP")

    monkeypatch.setattr(router_client.httpx, "AsyncClient", Client)
    token = router_client.xmla_query_scope.set({
        "model_id": "model", "deployed_versions": {"model": "v1"},
    })
    try:
        with pytest.raises(ValueError, match="Conflicting deployed version pins"):
            await router_client.get_model_field_surface(
                "model", "token", deployed_version_id="v2",
            )
    finally:
        router_client.xmla_query_scope.reset(token)


@pytest.mark.no_field_surface_stub
@pytest.mark.asyncio
async def test_field_surface_is_reused_only_while_its_revision_principal_and_persona_match(monkeypatch):
    router_client._field_surface_cache.clear()
    calls = []

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get(self, url, *, headers, params):
            calls.append((headers["Authorization"], dict(params)))
            return httpx.Response(200, json={
                "measures": ["m1"], "dimensions": ["d1"], "hierarchies": [],
                "deployed_version_id": params["expected_deployed_version_id"],
                "hidden_measures": ["m1"], "hidden_dimensions": ["d1"],
                "cacheable_with_model_revision": True,
                "glossary_descriptions": {"measures": {"m1": "Net revenue"}},
            }, request=httpx.Request("GET", url))

    monkeypatch.setattr(router_client.httpx, "AsyncClient", Client)

    now = [1000.0]
    monkeypatch.setattr(router_client.time, "monotonic", lambda: now[0])

    async def read(token="token", persona="business", version="v1", policy="epoch-1"):
        return await router_client.get_model_field_surface(
            "model", token, persona_id=persona,
            deployed_version_id=version, freshness_key=policy,
        )

    first = await read()
    first["measures"].clear()
    first["hidden_measures"].clear()
    assert (await read())["measures"] == {"m1"}
    # Bug-19449: adding one Excel Timeline sends requests for well over a few
    # seconds, and a described model is reused like any other.
    now[0] += 20
    assert (await read())["hidden_measures"] == {"m1"}
    assert len(calls) == 1
    await read(persona="technical")
    await read(token="another")
    await read(version="v2")
    await read(policy="epoch-2")
    assert len(calls) == 5
    now[0] += 3600
    await read()
    assert len(calls) == 6
    router_client._field_surface_cache.clear()


@pytest.mark.no_field_surface_stub
@pytest.mark.asyncio
async def test_field_surface_failure_cannot_become_empty_catalogue(monkeypatch):
    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get(self, url, **_kwargs):
            return httpx.Response(503, request=httpx.Request("GET", url))

    monkeypatch.setattr(router_client.httpx, "AsyncClient", Client)
    with pytest.raises(httpx.HTTPStatusError):
        await router_client.get_model_field_surface("model", "token")


@pytest.mark.asyncio
async def test_info_measures_are_available_to_every_persona_after_bind(monkeypatch):
    """Owner decision 2026-09-27: Info is the sole field-list exception.

    Business, Technical and CLS-restricted views all get the four protocol
    Info members; only model field identities are narrowed by the router.
    """
    measures = [
        {"id": "m1", "name": "revenue", "default_agg": "sum"},
        {"id": "m2", "name": "secret", "default_agg": "sum"},
    ]
    selected = {"persona": None}

    async def resolve(*_args, **_kwargs):
        return "model", "project", selected["persona"], "version"

    async def metadata(*_args, **_kwargs):
        return list(measures), [], []

    selected_personas = []

    async def surface(*_args, **kwargs):
        selected_personas.append(kwargs["persona_id"])
        return {"measures": {"m1"}, "dimensions": set(), "hierarchies": set()}

    async def no_kpis(*_args, **_kwargs):
        return []

    async def models(*_args, **_kwargs):
        return [{"id": "model", "project_id": "project", "project_slug": "project", "slug": "modely",
                 "deployed_version_id": "version", "trust_meta": {}}]

    async def freshness(*_args, **_kwargs):
        persona = selected["persona"]
        return {"model_id": "model", "model_slug": "modely", "project_slug": "project", "status": "active",
                "deployed_version_id": "version", "deploy_epoch": 1,
                "persona_slug": persona["slug"] if persona else None,
                "kpi_fingerprint": "unchanged"}

    monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)
    monkeypatch.setattr(xmla_server, "get_model_kpis", no_kpis)
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)

    request = '''<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
    <soap:Body><Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
    <RequestType>MDSCHEMA_MEASURES</RequestType>
    <Restrictions><RestrictionList/></Restrictions>
    <Properties><PropertyList><Catalog>modely</Catalog></PropertyList></Properties>
    </Discover></soap:Body></soap:Envelope>'''
    for persona in (
        None,
        {"id": "business", "slug": "business", "includes_hidden_columns": False},
        {"id": "technical", "slug": "technical", "includes_hidden_columns": True},
        {"id": "cls", "slug": "cls", "includes_hidden_columns": False,
         "restricted_column_ids": ["secret-column"]},
    ):
        selected["persona"] = persona
        root = ET.fromstring(request)
        response = await xmla_server._handle_discover(
            xmla_server._find_method(root), tenant_slug="tenant", jwt_token="jwt",
        )
        body = ET.fromstring(response.body)
        names = [
            child.text
            for row in body.iter() if row.tag.endswith("}row")
            for child in row if child.tag.endswith("}MEASURE_NAME")
        ]
        assert names.count("revenue") == 1
        assert "secret" not in names
        for info_name in (
            "_info_last_refreshed", "_info_source_system",
            "_info_owner", "_info_data_refreshed",
        ):
            assert names.count(info_name) == 1
    assert selected_personas == [None, "business", "technical", "cls"]


@pytest.mark.no_field_surface_stub
@pytest.mark.asyncio
async def test_authoritative_conformed_field_reaches_native_catalogue(monkeypatch):
    """Discover/Execute consume router identity; gateway owns no member union."""
    class Client:
        def __init__(self,**_kwargs):pass
        async def __aenter__(self):return self
        async def __aexit__(self,*_args):pass
        async def get(self,url,**_kwargs):
            return httpx.Response(200,request=httpx.Request('GET',url),json={
                'measures':['actual','budget'],'dimensions':['allowed'],'hierarchies':[],
                'deployed_version_id':'shared-version',
                'hidden_measures':[], 'hidden_dimensions':[],
                'grouping':{'mode':'multiple','conformed_dimensions':[
                    {'id':'shared','name':'Region','data_type':'TEXT','is_star_column':False,'bindings':[
                        {'fact_group_id':'a','dimension':{'id':'allowed','name':'a_region'}}]},
                    {'id':'shared-date','name':'Business date','data_type':'DATE','time_grain':'day',
                     'is_time_dim':True,'bindings':[
                        {'fact_group_id':'a','dimension':{'id':'a-date','name':'a_date'}}]}]}})
    monkeypatch.setattr(router_client.httpx,'AsyncClient',Client)
    router_client._field_surface_cache.clear()
    surface=await router_client.get_model_field_surface('facts','token',deployed_version_id='shared-version')
    assert surface.get('grouping',{}).get('conformed_dimensions',[{}])[0].get('name')=='Region'
    dimensions=router_client.dimensions_from_field_surface([
        {'id':'allowed','name':'a_region'},{'id':'denied','name':'secret'}],surface)
    assert [d['name'] for d in dimensions]==['a_region','Region','Business date']
    assert dimensions[1]['is_star_column'] is False
    # Bug-19758: a shared field named as a listed dimension is that one column.
    same_name=router_client.dimensions_from_field_surface([{'id':'allowed','name':'region'}],surface)
    assert [d['name'] for d in same_name]==['region','Business date']
    cube=build_cube_dimensions(dimensions,[])
    names={r['HIERARCHY_UNIQUE_NAME'] for r in mdschema._rows_hierarchies('facts',cube)}
    assert '[Dimensions].[Region]' in names
    # Bug-11741: the declared time classification reaches the XMLA catalogue.
    assert '[Time].[Business date]' in names
    shared_date=next(d for d in cube if d['name']=='Business date')
    assert date_level_names(shared_date)=={'Business date'}
    assert {r['DIMENSION_UNIQUE_NAME']:r['DIMENSION_TYPE'] for r in mdschema._rows_dimensions('facts',cube,{})}['[Time]']=='1'
    assert not any('secret' in name for name in names)
    surface['grouping']['conformed_dimensions'][0]['name']='mutated'
    again=await router_client.get_model_field_surface('facts','token',deployed_version_id='shared-version')
    assert again['grouping']['conformed_dimensions'][0]['name']=='Region'
