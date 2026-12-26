"""One catalogue per fact group: what is listed, what a name means, what a connection may ask."""
from __future__ import annotations

import asyncio
import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock

import pytest

from src.dax import mdschema, xmla_server
from src.dax.catalog_naming import AmbiguousCatalogError
from src.router_client import xmla_catalog_fact_group, xmla_query_scope

MODEL = "11111111-1111-4111-8111-111111111111"
PAYMENTS = "22222222-2222-4222-8222-222222222222"
TARGETS = "33333333-3333-4333-8333-333333333333"
VERSION = "44444444-4444-4444-8444-444444444444"
ANALYST = {"id": "55555555-5555-4555-8555-555555555555", "slug": "analyst", "name": "Analyst"}
GROUPS = [{"id": PAYMENTS, "slug": "payments", "name": "Payments"},
          {"id": TARGETS, "slug": "targets", "name": "Targets"}]
# The analyst's own field list holds no measure of Targets.
VIEWS = {"": GROUPS, "analyst": GROUPS[:1]}


def _model(views, personas):
    return {"id": MODEL, "slug": "modelz", "display_name": "Model Z", "tenant_slug": "acme",
            "project_slug": "p1", "project_id": "p", "deployed_version_id": VERSION,
            "personas": personas, "fact_group_views": views}


def test_each_usable_fact_group_is_listed_as_a_catalogue_and_a_cube():
    model = _model(VIEWS, [ANALYST])
    names = [row["CATALOG_NAME"] for row in mdschema._rows_catalogs("", [model])]
    assert names == [
        "acme__p1__modelz", "acme__p1__modelz__payments", "acme__p1__modelz__targets",
        "acme__p1__modelz__analyst", "acme__p1__modelz__analyst__payments",
    ]
    assert [row["CUBE_NAME"] for row in mdschema._rows_cubes("", [model])] == names
    described = {row["CATALOG_NAME"]: row["DESCRIPTION"] for row in mdschema._rows_catalogs("", [model])}
    assert described["acme__p1__modelz__analyst__payments"] == "Model Z Payments (Analyst)"
    # A model with one fact group lists exactly what it listed before.
    single = [row["CATALOG_NAME"] for row in mdschema._rows_catalogs("", [_model({}, [ANALYST])])]
    assert single == ["acme__p1__modelz", "acme__p1__modelz__analyst"]


@pytest.fixture
def stack(monkeypatch):
    state = {"personas": [ANALYST], "views": VIEWS}

    async def models(*_args, **_kwargs):
        return [_model({}, [])]

    async def personas(*_args, **_kwargs):
        return state["personas"]

    async def views(*_args, **_kwargs):
        return state["views"]

    async def freshness(*_args, **kwargs):
        return {"model_id": MODEL, "model_slug": "modelz", "project_slug": "p1", "status": "active",
                "deployed_version_id": VERSION, "deploy_epoch": 1,
                "persona_slug": "analyst" if kwargs.get("persona_id") else None,
                "kpi_fingerprint": "current"}

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    monkeypatch.setattr(xmla_server, "get_model_personas", personas)
    monkeypatch.setattr(xmla_server, "get_model_fact_group_views", views)
    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)
    return state


async def _resolve(catalog, *, address=None):
    """One request: resolve the catalogue, then apply the connection's own address."""
    async def request():
        if address:
            xmla_query_scope.set(address)
        resolved = await xmla_server._resolve_model_id(catalog, "acme", "token")
        await xmla_server._apply_catalog_scope(*resolved, "acme", "token")
        return resolved, xmla_catalog_fact_group.get(), dict(xmla_query_scope.get())

    # A task has its own context, as each request has.
    return await asyncio.create_task(request())


@pytest.mark.asyncio
async def test_a_catalogue_name_gives_its_model_persona_and_fact_group(stack):
    (model, _project, persona, _version), group, scope = await _resolve("acme__p1__modelz__targets")
    assert (model, persona, group, scope["fact_group_id"]) == (MODEL, None, TARGETS, TARGETS)
    (model, _project, persona, _version), group, scope = await _resolve("acme__p1__modelz__analyst__payments")
    assert (model, persona["slug"], group, scope["fact_group_id"]) == (MODEL, "analyst", PAYMENTS, PAYMENTS)
    # The whole-model catalogue names no group, and a later request does not inherit one.
    (model, _project, persona, _version), group, scope = await _resolve("acme__p1__modelz")
    assert (model, persona, group, scope) == (MODEL, None, None, {})


@pytest.mark.asyncio
async def test_a_group_the_persona_cannot_use_is_an_unknown_catalogue(stack):
    assert (await _resolve("acme__p1__modelz__analyst__targets"))[0][0] is None
    assert (await xmla_server._resolve_model_id("acme__p1__modelz__nowhere", "acme", "token"))[0] is None


@pytest.mark.asyncio
async def test_a_name_that_fits_a_persona_and_a_fact_group_is_refused(stack):
    stack["personas"] = [{"id": ANALYST["id"], "slug": "payments", "name": "Payments"}]
    stack["views"] = {"": GROUPS, "payments": []}
    with pytest.raises(AmbiguousCatalogError) as refused:
        await xmla_server._resolve_model_id("acme__p1__modelz__payments", "acme", "token")
    assert str(refused.value) == (
        "Catalog 'acme__p1__modelz__payments' is ambiguous: it fits more than one view of the model "
        "(fact group payments, persona payments). Give the persona and the fact group different names.")
    # The other group's name still means one thing.
    assert (await _resolve("acme__p1__modelz__targets"))[1] == TARGETS


@pytest.mark.asyncio
async def test_a_connection_address_that_names_another_fact_group_is_refused(stack):
    with pytest.raises(xmla_server.XmlaScopeConflictError):
        await _resolve("acme__p1__modelz__targets", address={"model_id": MODEL, "fact_group_id": PAYMENTS})
    _resolved, group, scope = await _resolve(
        "acme__p1__modelz__targets", address={"model_id": MODEL, "fact_group_id": TARGETS})
    assert (group, scope["fact_group_id"]) == (TARGETS, TARGETS)


@pytest.mark.asyncio
async def test_a_group_catalogue_is_named_by_the_deployed_model_not_by_an_edit(monkeypatch):
    """Bug-13210: concurrent callers share the owner's scoped deployed answer."""
    import asyncio
    import httpx

    from src import router_client

    asked = []
    persona_group = PAYMENTS

    async def router(request):
        await asyncio.sleep(0)
        asked.append(request.url.path)
        groups = [{"id": PAYMENTS, "slug": "payments", "name": "Payments"},
                  {"id": TARGETS, "slug": "targets", "name": "Targets"}]
        if request.url.params.get("persona_id"):
            groups = [group for group in groups if group["id"] == persona_group]
        return httpx.Response(200, json={"fact_groups": groups})

    real = httpx.AsyncClient
    monkeypatch.setattr(router_client.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(router), **kw))
    router_client._fact_group_views_cache.clear()
    answers = await asyncio.gather(*[
        router_client.get_model_fact_group_views(
            MODEL, "acme", "token", [ANALYST], VERSION, model_generation=("1", "0"),
        )
        for _ in range(4)
    ])
    views = answers[0]
    assert all(answer == views for answer in answers)
    assert views == {"": [{"id": PAYMENTS, "slug": "payments", "name": "Payments"},
                          {"id": TARGETS, "slug": "targets", "name": "Targets"}],
                     "analyst": [{"id": PAYMENTS, "slug": "payments", "name": "Payments"}]}
    # Only the router's answer is asked: neither the whole field list (Bug-11288)
    # nor the model being edited is read.
    assert set(asked) == {f"/api/v1/models/{MODEL}/fact-groups"}
    assert len(asked) == 2  # One whole-model answer and one persona answer.

    persona_group = TARGETS
    changed = await router_client.get_model_fact_group_views(
        MODEL, "acme", "token", [ANALYST], VERSION, model_generation=("1", "1"),
    )
    assert changed["analyst"] == [{"id": TARGETS, "slug": "targets", "name": "Targets"}]
    assert len(asked) == 4


@pytest.mark.asyncio
async def test_cold_catalogue_discovery_shares_client_and_preserves_all_views(monkeypatch):
    """Bug-13391: cold Discover overlaps models with one client and keeps every row."""
    models = [dict(_model({}, []), id=f"model-{i}", slug=f"model{i}")
              for i in range(6)]
    calls = {"personas": [], "views": [], "active": 0, "peak": 0, "completed": 0,
             "pipelined": False, "clients": []}

    async def listed(*_args):
        return models

    async def personas(model_id, *_args, **_kwargs):
        calls["personas"].append(model_id)
        calls["clients"].append(_kwargs["client"])
        calls["active"] += 1
        calls["peak"] = max(calls["peak"], calls["active"])
        await asyncio.sleep(0)
        calls["active"] -= 1
        calls["completed"] += 1
        return [ANALYST]

    async def views(model_id, _tenant, _jwt, found_personas, _version, *, client):
        assert found_personas == [ANALYST]
        calls["clients"].append(client)
        calls["views"].append(model_id)
        calls["pipelined"] |= calls["completed"] < len(models)
        await asyncio.sleep(0)
        return VIEWS

    monkeypatch.setattr(xmla_server, "_tenant_from_jwt", lambda _token: "acme")
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", listed)
    monkeypatch.setattr(xmla_server, "get_model_personas", personas)
    monkeypatch.setattr(xmla_server, "get_model_fact_group_views", views)

    response = await xmla_server._build_catalogs_all_tenants("token", "", {})
    rows = [element for element in ET.fromstring(response.body).iter()
            if element.tag.rsplit("}", 1)[-1] == "row"]
    actual = [{cell.tag.rsplit("}", 1)[-1]: cell.text or "" for cell in row}
              for row in rows]
    expected = [
        (f"acme__p1__model{i}{suffix}", f"Model Z{caption}")
        for i in range(len(models))
        for suffix, caption in (
            ("", ""), ("__payments", " Payments"), ("__targets", " Targets"),
            ("__analyst", " (Analyst)"),
            ("__analyst__payments", " Payments (Analyst)"),
        )
    ]
    assert [(row["CATALOG_NAME"], row["DESCRIPTION"]) for row in actual] == expected
    assert all(set(row) == {"CATALOG_NAME", "DESCRIPTION", "ROLES", "DATE_MODIFIED",
                            "COMPATIBILITY_LEVEL", "TYPE"} for row in actual)
    assert set(calls["personas"]) == set(calls["views"]) == {m["id"] for m in models}
    assert len(calls["personas"]) == len(calls["views"]) == len(models)
    assert calls["peak"] == len(models)
    assert len({id(client) for client in calls["clients"]}) == 1
    assert calls["pipelined"]


@pytest.mark.asyncio
async def test_catalogue_discovery_faults_when_one_model_metadata_times_out(monkeypatch):
    """Bug-13210: a timed-out model cannot disappear from a successful Discover."""
    models = [dict(_model({}, []), id=f"model-{i}", slug=f"model{i}") for i in range(2)]

    async def listed(*_args):
        return models

    async def personas(model_id, *_args, **_kwargs):
        if model_id == "model-1":
            raise TimeoutError("model metadata did not answer")
        return [ANALYST]

    async def views(*_args, **_kwargs):
        return VIEWS

    monkeypatch.setattr(xmla_server, "_tenant_from_jwt", lambda _token: "acme")
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", listed)
    monkeypatch.setattr(xmla_server, "get_model_personas", personas)
    monkeypatch.setattr(xmla_server, "get_model_fact_group_views", views)

    response = await xmla_server._build_catalogs_all_tenants("token", "", {})
    root = ET.fromstring(response.body)
    assert root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is not None
    assert not any(element.tag.endswith("}row") for element in root.iter())


@pytest.mark.asyncio
async def test_catalogue_discovery_faults_when_project_listing_is_partial(monkeypatch):
    """Bug-13210: neither XMLA catalogue endpoint may publish a shorter model list."""
    from src.router_client import TenantModelListing

    async def partial(*_args, **_kwargs):
        return TenantModelListing([_model({}, [])], ("missing-project",))

    monkeypatch.setattr(xmla_server, "_tenant_from_jwt", lambda _token: "acme")
    monkeypatch.setattr(xmla_server, "_list_all_models_for_tenant", partial)

    response = await xmla_server._build_catalogs_all_tenants("token", "", {})
    root = ET.fromstring(response.body)
    assert root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is not None
    assert not any(element.tag.endswith("}row") for element in root.iter())

    method = ET.fromstring(
        "<Discover><RequestType>MDSCHEMA_CATALOGS</RequestType>"
        "<Properties><PropertyList/></Properties></Discover>"
    )
    tenant_response = await xmla_server._handle_discover(method, "acme", "token")
    tenant_root = ET.fromstring(tenant_response.body)
    assert tenant_root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is not None
    assert not any(element.tag.endswith("}row") for element in tenant_root.iter())


@pytest.mark.asyncio
async def test_partial_catalogue_listing_faults_after_concurrent_complete_listing(monkeypatch):
    """Bug-13210: another request cannot clear this request's incomplete result."""
    from src import router_client

    partial_ready = asyncio.Event()
    complete_done = asyncio.Event()
    calls = 0

    async def uncached(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return [_model({}, [])], (("missing-project",) if calls == 1 else ())

    async def interleaved_listing(tenant, token):
        listing = await router_client.list_all_models_for_tenant(
            tenant, token, use_cache=False,
        )
        if listing.failed_projects:
            partial_ready.set()
            await complete_done.wait()
        return listing

    router_client._reset_metadata_caches_for_tests()
    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", uncached)
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", interleaved_listing)
    method = ET.fromstring(
        "<Discover><RequestType>MDSCHEMA_CATALOGS</RequestType>"
        "<Properties><PropertyList/></Properties></Discover>"
    )
    try:
        partial_request = asyncio.create_task(
            xmla_server._handle_discover(method, "acme", "token")
        )
        await partial_ready.wait()
        complete = await router_client.list_all_models_for_tenant(
            "acme", "token", use_cache=False,
        )
        assert complete.failed_projects == ()
        complete_done.set()
        response = await partial_request
        root = ET.fromstring(response.body)
        assert root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is not None
        assert not any(element.tag.endswith("}row") for element in root.iter())
    finally:
        complete_done.set()
        router_client._reset_metadata_caches_for_tests()


@pytest.mark.asyncio
async def test_catalogue_discover_reads_model_list_once(monkeypatch, stack):
    """Bug-13391: a cold catalogue uses the first live model list for enrichment."""
    listed = AsyncMock(return_value=[_model({}, [])])
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", listed)
    repeated = AsyncMock(side_effect=AssertionError("second model list"))
    monkeypatch.setattr(xmla_server, "list_models_for_tenant", repeated)
    method = ET.fromstring(
        '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">'
        '<RequestType>MDSCHEMA_CATALOGS</RequestType>'
        '<Restrictions><RestrictionList/></Restrictions>'
        '<Properties><PropertyList/></Properties></Discover>'
    )
    response = await xmla_server._handle_discover(method, "acme", "token")
    assert response.status_code == 200
    assert b"Fault" not in response.body
    assert response.body.count(b"<row>") == 5
    listed.assert_awaited_once_with("acme", "token")
    repeated.assert_not_awaited()


@pytest.mark.asyncio
async def test_catalogue_persona_and_views_use_supplied_http_client(monkeypatch):
    """Bug-13391: shared Discover transport serves both owners without client fan-out."""
    import httpx
    from src import router_client

    asked = []

    async def owner(request):
        asked.append(request.url.path)
        if request.url.path.endswith("/personas"):
            return httpx.Response(200, json=[ANALYST])
        groups = GROUPS[:1] if request.url.params.get("persona_id") else GROUPS
        return httpx.Response(200, json={"fact_groups": groups})

    client = httpx.AsyncClient(transport=httpx.MockTransport(owner))
    bypass = router_client._metadata_cache_bypass.set(True)
    try:
        async with client:
            monkeypatch.setattr(
                router_client.httpx, "AsyncClient",
                lambda **_kw: pytest.fail("created a second HTTP client"),
            )
            personas = await router_client.get_model_personas(
                MODEL, "acme", "token", project_id="p", client=client,
            )
            views = await router_client.get_model_fact_group_views(
                MODEL, "acme", "token", personas, VERSION, client=client,
            )
    finally:
        router_client._metadata_cache_bypass.reset(bypass)
    assert personas == [ANALYST]
    assert views == VIEWS
    assert asked == [
        f"/api/v1/projects/p/models/{MODEL}/personas",
        f"/api/v1/models/{MODEL}/fact-groups",
        f"/api/v1/models/{MODEL}/fact-groups",
    ]


@pytest.mark.asyncio
async def test_catalogue_client_stays_open_for_inflight_owner_after_disconnect(monkeypatch):
    """Bug-13391: another Discover can finish a shared owner read after cancellation."""
    started = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            closed.set()

    async def personas(*_args, **_kwargs):
        started.set()
        await release.wait()
        assert not closed.is_set()
        return [ANALYST]

    async def views(*_args, **_kwargs):
        assert not closed.is_set()
        return VIEWS

    monkeypatch.setattr(xmla_server, "fact_group_view_client", Client)
    monkeypatch.setattr(xmla_server, "get_model_personas", personas)
    monkeypatch.setattr(xmla_server, "get_model_fact_group_views", views)
    request = asyncio.create_task(
        xmla_server._enrich_catalogue_models([_model({}, [])], "acme", "token")
    )
    await started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert not closed.is_set()
    release.set()
    await closed.wait()


@pytest.mark.asyncio
async def test_restricted_discover_reuses_views_loaded_for_catalogue_resolution(monkeypatch, stack):
    """Bug-13391: one Discover does not repeat the resolved view's governed call."""
    calls = {"personas": 0, "views": 0}

    async def personas(*_args, **_kwargs):
        calls["personas"] += 1
        return [ANALYST]

    async def views(*_args, **_kwargs):
        calls["views"] += 1
        return VIEWS

    monkeypatch.setattr(xmla_server, "get_model_personas", personas)
    monkeypatch.setattr(xmla_server, "get_model_fact_group_views", views)
    token = xmla_server._resolved_catalogue_views.set({})
    try:
        resolved = await xmla_server._resolve_model_id(
            "acme__p1__modelz__targets", "acme", "token",
        )
        enriched = await xmla_server._enrich_catalogue_models(
            [_model({}, [])], "acme", "token",
        )
        assert calls == {"personas": 1, "views": 1}
        changed = await xmla_server._enrich_catalogue_models(
            [dict(_model({}, []), deployed_version_id="new-version")], "acme", "token",
        )
    finally:
        xmla_server._resolved_catalogue_views.reset(token)
    assert resolved[0] == MODEL
    assert enriched[0]["personas"] == [ANALYST]
    assert enriched[0]["fact_group_views"] == VIEWS
    assert changed[0]["fact_group_views"] == VIEWS
    assert calls == {"personas": 2, "views": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
async def test_a_name_that_fits_a_group_of_one_model_and_another_whole_model_is_refused(monkeypatch, stack, order):
    """A model slug may hold the separator: "sales" + "payments" and the model "sales__payments"."""
    other = "66666666-6666-4666-8666-666666666666"
    both = [dict(_model({}, []), slug="sales"), dict(_model({}, []), id=other, slug="sales__payments")]

    async def models(*_args, **_kwargs):
        return [both[index] for index in order]

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    stack["personas"] = []
    with pytest.raises(AmbiguousCatalogError) as refused:
        await xmla_server._resolve_model_id("acme__p1__sales__payments", "acme", "token")
    assert "model sales fact group payments" in str(refused.value)
    assert "model sales__payments" in str(refused.value)
    assert xmla_catalog_fact_group.get() is None
    # A name only one target fits is still served.
    assert (await _resolve("acme__p1__sales__targets"))[1] == TARGETS


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
@pytest.mark.parametrize("catalog, other_slug, failed_lookup", [
    ("acme__p1__sales__payments", "sales__payments", "get_model_fact_group_views"),
    ("acme__p1__sales__payments", "sales__payments", "get_model_personas"),
    ("acme__p1__sales__analyst", "sales", "get_model_personas"),
])
async def test_a_possible_match_that_could_not_be_read_never_lets_another_model_be_served(
    monkeypatch, stack, order, catalog, other_slug, failed_lookup,
):
    """The target that answered is not unique when another possible target could not be read."""
    other = "66666666-6666-4666-8666-666666666666"
    both = [dict(_model({}, []), slug="sales"),
            dict(_model({}, []), id=other, slug=other_slug,
                 **({"project_id": "other-project", "project_slug": "p2"} if other_slug == "sales" else {}))]

    async def models(*_args, **_kwargs):
        return [both[index] for index in order]

    async def unreachable(model_id, *_args, **_kwargs):
        if model_id == MODEL:
            raise TimeoutError("required metadata not answered")
        return [ANALYST]

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    monkeypatch.setattr(xmla_server, failed_lookup, unreachable)
    with pytest.raises(xmla_server.XmlaMetadataUnavailableError):
        await xmla_server._resolve_model_id(catalog, "acme", "token")
    assert xmla_catalog_fact_group.get() is None
    # A name no unread model could hold is still served.
    assert (await xmla_server._resolve_model_id("acme__p1__sales", "acme", "token"))[0] == MODEL


@pytest.mark.asyncio
async def test_a_user_with_several_personas_gets_each_personas_group_catalogues(monkeypatch):
    """Without a persona the owner asks the user to choose one; each persona is still asked on its own."""
    import httpx

    from src import router_client

    desk = {"id": "77777777-7777-4777-8777-777777777777", "slug": "desk", "name": "Desk"}
    groups = [{"id": PAYMENTS, "slug": "payments", "name": "Payments"},
              {"id": TARGETS, "slug": "targets", "name": "Targets"}]
    asked = []
    active = 0
    peak = 0

    async def router(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        persona = request.url.params.get("persona_id")
        asked.append(persona)
        if persona is None:
            return httpx.Response(403, json={"detail": "You have multiple personas assigned — please select one"})
        return httpx.Response(200, json={"fact_groups": groups if persona == ANALYST["id"] else groups[:1]})

    real = httpx.AsyncClient
    monkeypatch.setattr(router_client.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(router), **kw))
    router_client._fact_group_views_cache.clear()
    views = await router_client.get_model_fact_group_views(
        MODEL, "acme", "token", [ANALYST, desk], VERSION, model_generation=("1", "1"),
    )
    assert views == {"analyst": groups, "desk": groups[:1]}
    assert set(asked) == {None, ANALYST["id"], desk["id"]}
    assert peak == 2
    views["analyst"][0]["name"] = "Changed by caller"
    cached = await router_client.get_model_fact_group_views(
        MODEL, "acme", "token", [ANALYST, desk], VERSION, model_generation=("1", "1"),
    )
    assert cached["analyst"] == groups
    assert len(asked) == 3
    # An answer that fails for another reason is an error, never "no groups".
    monkeypatch.setattr(router_client.httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(lambda _request: httpx.Response(503)), **kw))
    for force_fresh in (True, False):
        if not force_fresh:
            router_client._fact_group_views_cache.clear()
        bypass = router_client._metadata_cache_bypass.set(force_fresh)
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await router_client.get_model_fact_group_views(MODEL, "acme", "token", [ANALYST, desk], VERSION)
        finally:
            router_client._metadata_cache_bypass.reset(bypass)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
@pytest.mark.parametrize("handler", ["discover", "dmv", "execute"])
async def test_unavailable_persona_metadata_faults_before_scope_or_execution(monkeypatch, order, handler):
    """A qualified persona catalogue whose personas cannot be read gets the
    existing retryable fault on every XMLA entry."""
    other = "66666666-6666-4666-8666-666666666666"
    both = [dict(_model({}, []), slug="sales"),
            dict(_model({}, []), id=other, slug="sales", project_id="other-project", project_slug="p2")]

    async def models(*_args, **_kwargs):
        return [both[index] for index in order]

    async def personas(model_id, *_args, **_kwargs):
        if model_id == MODEL:
            raise TimeoutError("required persona metadata not answered")
        return [ANALYST]

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    monkeypatch.setattr(xmla_server, "get_model_personas", personas)
    scope = AsyncMock(side_effect=AssertionError("Unavailable metadata must not apply catalogue scope"))
    execute = AsyncMock(side_effect=AssertionError("Unavailable metadata must not execute a query"))
    monkeypatch.setattr(xmla_server, "_apply_catalog_scope", scope)
    monkeypatch.setattr(xmla_server, "execute_query", execute)

    async def request():
        xmla_query_scope.set({})
        properties = '<Properties><PropertyList><Catalog>acme__p1__sales__analyst</Catalog></PropertyList></Properties>'
        if handler == "discover":
            method = xmla_server.ET.fromstring(
                '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">'
                '<RequestType>MDSCHEMA_MEASURES</RequestType>' + properties + '</Discover>')
            response = await xmla_server._handle_discover(method, "acme", "token")
        else:
            statement = ('SELECT * FROM $SYSTEM.TMSCHEMA_MEASURES' if handler == "dmv"
                         else 'SELECT [Measures].[amount] ON 0 FROM [acme__p1__sales__analyst]')
            method = xmla_server.ET.fromstring(
                '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis">'
                '<Command><Statement>' + statement + '</Statement></Command>' + properties + '</Execute>')
            response = await xmla_server._handle_execute(method, "acme", "token")
        assert response.status_code == 200
        assert b"Fault" in response.body
        assert b"temporarily unavailable" in response.body
        assert xmla_query_scope.get() == {}
        assert xmla_catalog_fact_group.get() is None

    await asyncio.create_task(request())
    scope.assert_not_awaited()
    execute.assert_not_awaited()


async def _catalogue_request(handler, catalog, scope=None):
    """One Discover, DMV or Execute request that names a catalogue."""
    xmla_query_scope.set(scope or {})
    properties = f'<Properties><PropertyList><Catalog>{catalog}</Catalog></PropertyList></Properties>'
    if handler == "discover":
        method = xmla_server.ET.fromstring(
            '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">'
            '<RequestType>MDSCHEMA_MEASURES</RequestType>' + properties + '</Discover>')
        return await xmla_server._handle_discover(method, "acme", "token")
    statement = ('SELECT * FROM $SYSTEM.TMSCHEMA_MEASURES' if handler == "dmv"
                 else f'SELECT [Measures].[amount] ON 0 FROM [{catalog}]')
    method = xmla_server.ET.fromstring(
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis">'
        '<Command><Statement>' + statement + '</Statement></Command>' + properties + '</Execute>')
    return await xmla_server._handle_execute(method, "acme", "token")


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", ["discover", "execute", "fresh-discover"])
@pytest.mark.parametrize(("detail", "reason", "choice"), [
    ("You have multiple personas assigned — please select one", "multiple personas", True),
    ("You are not assigned to this persona", "not assigned to this persona", False),
    ({"error_code": "PERSONA_ASSIGNMENT_REQUIRED", "message": "This model requires a persona."},
     "This model requires a persona.", False),
])
async def test_model_access_fault_reports_the_governed_refusal(
    monkeypatch, stack, handler, detail, reason, choice,
):
    """Bug-14518 and Bug-11871."""
    import httpx

    catalog = "acme__p1__modelz"
    request = httpx.Request("GET", "https://model-service.test/measures")
    failure = httpx.HTTPStatusError(
        "Access denied for https://model-service.test/measures",
        request=request, response=httpx.Response(403, request=request, json={"detail": detail}),
    )
    denied = AsyncMock(side_effect=failure)
    execute = AsyncMock(side_effect=AssertionError("A persona refusal must not execute a query"))
    if handler == "fresh-discover":
        monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", denied)
        handler = "discover"
    else:
        monkeypatch.setattr(xmla_server, "get_model_measures", denied)
    monkeypatch.setattr(xmla_server, "execute_query", execute)

    response = await _catalogue_request(handler, catalog)

    assert response.status_code == 403
    assert reason.encode() in response.body
    assert (b"persona-specific catalogue" in response.body) == choice
    assert (b"catalogue discovery" in response.body) == choice
    assert b"model-service.test" not in response.body
    execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", ["discover", "dmv", "execute"])
@pytest.mark.parametrize("listing", ["partial", "failed"])
async def test_an_incomplete_model_listing_faults_instead_of_serving_another_project(
    monkeypatch, handler, listing,
):
    """Bug-11420: project p1 holds sales/analyst but its listing failed. A name
    p1 could hold must not resolve to anything over the projects that listed."""
    from src import router_client

    other = "66666666-6666-4666-8666-666666666666"
    surviving = dict(_model({}, []), id=other, slug="sales", project_id="p2", project_slug="p2")

    async def uncached(*_args, **_kwargs):
        if listing == "failed":
            raise TimeoutError("project listing not answered")
        return [dict(surviving)], ("p1",)  # one project could not be listed

    async def personas(*_args, **_kwargs):
        return [ANALYST]

    router_client._reset_metadata_caches_for_tests()
    monkeypatch.setattr(router_client, "list_projects", AsyncMock(return_value=[]))
    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", uncached)
    monkeypatch.setattr(xmla_server, "get_model_personas", personas)
    scope = AsyncMock(side_effect=AssertionError("An incomplete listing must not apply catalogue scope"))
    execute = AsyncMock(side_effect=AssertionError("An incomplete listing must not execute a query"))
    monkeypatch.setattr(xmla_server, "_apply_catalog_scope", scope)
    monkeypatch.setattr(xmla_server, "execute_query", execute)

    async def request():
        response = await _catalogue_request(handler, "acme__p1__sales__analyst")
        assert response.status_code == 200
        assert b"Fault" in response.body
        assert b"temporarily unavailable" in response.body

    try:
        await asyncio.create_task(request())
    finally:
        router_client._reset_metadata_caches_for_tests()
    scope.assert_not_awaited()
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_incomplete_listing_still_resolves_a_model_id_it_found(monkeypatch):
    """Bug-11420 boundary: a model id is unique, so a partial listing that holds
    it still answers; only an id it does not hold is unavailable."""
    from src import router_client

    async def uncached(*_args, **_kwargs):
        return [_model({}, [])], ("p1",)

    router_client._reset_metadata_caches_for_tests()
    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", uncached)
    try:
        assert (await xmla_server._resolve_model_id(MODEL, "acme", "token"))[0] == MODEL
        with pytest.raises(xmla_server.XmlaMetadataUnavailableError):
            await xmla_server._resolve_model_id(
                "66666666-6666-4666-8666-666666666666", "acme", "token")
    finally:
        router_client._reset_metadata_caches_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize(("failed", "catalog", "served"), [
    # Another project's outage does not block a name qualified to p1.
    (("p2",), "acme__p1__modelz", True),
    (("p2",), "ACME__P1__MODELZ__analyst", True),
    # A name inside the failed project's prefix may live there.
    (("p2",), "acme__p2__modelz", False),
    # Bug-11579: a legacy name is no catalogue name at all, so no project,
    # read or unread, can hold it: it is unknown, not unavailable.
    (("p2",), "modelz", None),
    # Separator collision: every name of project 'p1__modelz' starts with
    # 'acme__p1__modelz__', so the persona view may live there; the bare model
    # name has one part too few to be one of its catalogues.
    (("p1__modelz",), "acme__p1__modelz__analyst", False),
    (("p1__modelz",), "acme__p1__modelz", True),
])
async def test_a_failed_project_blocks_only_names_it_could_hold(
    monkeypatch, failed, catalog, served,
):
    """Bug-11578: one project's failed listing must not make every qualified
    catalogue of the tenant unavailable, only those the project could hold."""
    from src import router_client

    async def uncached(*_args, **_kwargs):
        return [_model({}, [])], failed

    async def personas(*_args, **_kwargs):
        return [ANALYST]

    async def views(*_args, **_kwargs):
        return {}

    router_client._reset_metadata_caches_for_tests()
    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", uncached)
    monkeypatch.setattr(xmla_server, "get_model_personas", personas)
    monkeypatch.setattr(xmla_server, "get_model_fact_group_views", views)
    try:
        if served is not False:
            resolved = (await xmla_server._resolve_model_id(catalog, "acme", "token"))[0]
            assert resolved == (MODEL if served else None)
        else:
            with pytest.raises(xmla_server.XmlaMetadataUnavailableError):
                await xmla_server._resolve_model_id(catalog, "acme", "token")
    finally:
        router_client._reset_metadata_caches_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", ["discover", "dmv", "execute"])
async def test_a_qualified_catalogue_connects_while_another_project_is_down(monkeypatch, handler):
    """Bug-11578: every XMLA entry serves acme__p1__modelz while project p2's
    listing fails, instead of answering the retryable fault."""
    from src import router_client

    class Reached(Exception):
        pass

    async def uncached(*_args, **_kwargs):
        return [_model({}, [])], ("p2",)

    router_client._reset_metadata_caches_for_tests()
    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", uncached)
    async def freshness(*_args, **_kwargs):
        return {"model_id": MODEL, "model_slug": "modelz", "project_slug": "p1", "status": "active",
                "deployed_version_id": VERSION, "deploy_epoch": 1,
                "persona_slug": None, "kpi_fingerprint": "current"}

    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)
    scope = AsyncMock(side_effect=Reached())
    monkeypatch.setattr(xmla_server, "_apply_catalog_scope", scope)

    async def request():
        try:
            response = await _catalogue_request(handler, catalog="acme__p1__modelz")
        except Reached:
            return
        assert b"Fault" not in response.body

    try:
        await asyncio.create_task(request())
    finally:
        router_client._reset_metadata_caches_for_tests()
    assert scope.await_args.args[0] == MODEL


# Bug-11579 (owner ruling 17 Oct, constitution 1.6a): a catalogue resolves
# only by its qualified name or its id. Every legacy unqualified spelling is
# refused as unknown, however many readings it once had: one reading
# (Bug-11421 boundary), a model and a persona view (Bug-11421), or two
# splits at different slug lengths (Bug-11579).
_SALES_EU = "66666666-6666-4666-8666-666666666666"
_EU_ANALYST = {"id": "77777777-7777-4777-8777-777777777777", "slug": "eu_analyst"}
_LEGACY_LISTINGS = {
    "one model": ([dict(_model({}, []), slug="sales_analyst")], {}),
    "one persona view": (
        [dict(_model({}, []), slug="sales")], {MODEL: [ANALYST]}),
    "model and persona view": (
        [dict(_model({}, []), slug="sales_analyst"),
         dict(_model({}, []), id=_SALES_EU, slug="sales", project_id="p2", project_slug="p2")],
        {_SALES_EU: [ANALYST]}),
    "two slug lengths": (
        [dict(_model({}, []), slug="sales_eu"),
         dict(_model({}, []), id=_SALES_EU, slug="sales", project_id="p2", project_slug="p2")],
        {MODEL: [ANALYST], _SALES_EU: [_EU_ANALYST]}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_mode", ["unscoped", "scoped"])
@pytest.mark.parametrize("listing", list(_LEGACY_LISTINGS))
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("handler", ["discover", "dmv", "execute"])
async def test_a_legacy_unqualified_name_is_an_unknown_catalogue(monkeypatch, listing, reverse, handler, scope_mode):
    """Bare model slugs and <model>_<persona> names are never read: every XMLA
    entry answers the unknown-catalogue fault that tells the user to reconnect
    with the qualified name or the id. Nothing is scoped or executed."""
    found, personas_of = _LEGACY_LISTINGS[listing]
    catalog = "sales_eu_analyst" if listing == "two slug lengths" else "sales_analyst"

    async def models(*_args, **_kwargs):
        return list(reversed(found)) if reverse else list(found)

    async def personas(model_id, *_args, **_kwargs):
        return personas_of.get(model_id, [])

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    monkeypatch.setattr(xmla_server, "get_model_personas", personas)
    assert await xmla_server._resolve_model_id(catalog, "acme", "token") == (None, "", None, None)

    execute = AsyncMock(side_effect=AssertionError("An unknown catalogue must not execute a query"))
    monkeypatch.setattr(xmla_server, "execute_query", execute)

    async def request():
        connection_scope = {"model_id": MODEL} if scope_mode == "scoped" else {}
        response = await _catalogue_request(handler, catalog, connection_scope)
        assert response.status_code == (404 if handler == "discover" else 200)
        assert b"not found" in response.body
        assert b"qualified catalogue name" in response.body
        assert b"ambiguous" not in response.body
        assert xmla_query_scope.get().get("model_id") == connection_scope.get("model_id")
        assert not xmla_query_scope.get().get("fact_group_id")
        assert xmla_catalog_fact_group.get() is None

    await asyncio.create_task(request())
    execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_a_qualified_name_never_meets_a_legacy_reading(monkeypatch, reverse):
    """A model slug may itself contain the separator. Model 'acme__p1__sales'
    of project p2 once offered a legacy reading of 'acme__p1__sales', the
    qualified name of p1/sales; with legacy names gone the qualified name
    names p1/sales alone, in either listing order."""
    found = [dict(_model({}, []), slug="sales"),
             dict(_model({}, []), id=_SALES_EU, slug="acme__p1__sales",
                  project_id="p2", project_slug="p2")]

    async def models(*_args, **_kwargs):
        return list(reversed(found)) if reverse else list(found)

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    assert (await xmla_server._resolve_model_id("acme__p1__sales", "acme", "token"))[0] == MODEL
    assert (await xmla_server._resolve_model_id(
        "acme__p2__acme__p1__sales", "acme", "token"))[0] == _SALES_EU


@pytest.mark.asyncio
async def test_a_display_name_is_not_a_catalogue_name(monkeypatch):
    """Owner rule: a catalogue is matched by its qualified name or its id only."""
    async def models(*_args, **_kwargs):
        return [_model({}, [])]

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    assert (await xmla_server._resolve_model_id("Model Z", "acme", "token"))[0] is None
    assert (await xmla_server._resolve_model_id("modelz", "acme", "token"))[0] is None
    assert (await xmla_server._resolve_model_id("acme__p1__modelz", "acme", "token"))[0] == MODEL
