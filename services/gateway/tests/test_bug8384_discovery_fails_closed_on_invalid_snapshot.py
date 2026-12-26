"""Bug-8384: MDSCHEMA_SETS must not hide a broken deployed serving authority.

`get_model_named_sets` now requests `deployed_only=true`, so the model-service
can answer 409 DEPLOYED_SNAPSHOT_INVALID — a NEW, genuinely-broken-state error
class on the discovery path. That path's blanket `except Exception: warning`
would render an EMPTY set catalogue in Excel with no error, which is
indistinguishable from "this model has no named sets": the same deceptive-empty
failure Bug-7254 rejected on the Execute path, which re-raises for exactly this
reason. Discovery and Execute must agree.

Catalogue-service failures (HTTP 5xx, 503, and transport errors) must also
return the metadata-unavailable SOAP fault rather than advertising or caching
an empty set/KPI catalogue.
"""
from __future__ import annotations

import httpx
import pytest
from defusedxml import ElementTree as ET

from src.dax import xmla_server as xs




def _discover_xml(request_type: str, catalog: str, restrictions_xml: str = "") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>{request_type}</RequestType>
      <Restrictions><RestrictionList>{restrictions_xml}</RestrictionList></Restrictions>
      <Properties><PropertyList><Catalog>{catalog}</Catalog></PropertyList></Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>"""


def _assert_metadata_unavailable_fault(resp) -> None:
    body = resp.body.decode("utf-8")
    assert resp.status_code == 200
    assert resp.headers.get("retry-after") == "1"
    root = ET.fromstring(body)
    fault = root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault")
    assert fault is not None, body
    assert fault.findtext("{http://schemas.xmlsoap.org/soap/envelope/}faultcode") == (
        xs.XMLA_SERVER_FAULT_CODE
    )
    error = fault.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Error")
    assert error is not None, body
    assert "temporarily unavailable. Retry the request" in (
        error.attrib.get("Description") or ""
    )
    assert "<return>" not in body


def _status_error(status_code: int, **response_kwargs) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://model-service/named-sets")
    response = httpx.Response(status_code, request=request, **response_kwargs)
    return httpx.HTTPStatusError("boom", request=request, response=response)


@pytest.fixture
def _patched(monkeypatch):
    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "proj-1", None, None

    async def fake_measures(model_id, tenant_slug, jwt_token, **kw):
        return [{"id": "m1", "name": "Revenue", "default_agg": "sum"}]

    async def fake_dimensions(model_id, tenant_slug, jwt_token, **kw):
        return [{"id": "d1", "name": "Region", "source": "column"}]

    async def fake_hierarchies(model_id, tenant_slug, jwt_token, **kw):
        return []

    async def fake_list_all(tenant_slug, jwt_token):
        return [{"id": "model-1", "project_id": "proj-1", "trust_meta": {}}]

    monkeypatch.setattr(xs, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xs, "get_model_measures", fake_measures)
    monkeypatch.setattr(xs, "get_model_dimensions", fake_dimensions)
    monkeypatch.setattr(xs, "get_model_hierarchies", fake_hierarchies)
    monkeypatch.setattr(xs, "list_all_models_for_tenant", fake_list_all)


async def _discover(
    request_type: str = "MDSCHEMA_SETS",
    catalog: str = "model_1",
    restrictions_xml: str = "",
):
    root = ET.fromstring(_discover_xml(request_type, catalog, restrictions_xml))
    method_el = xs._find_method(root)
    return await xs._handle_discover(
        method_el, tenant_slug="acme", jwt_token="tok",
    )


@pytest.mark.asyncio
async def test_409_invalid_deployed_snapshot_returns_a_diagnosable_soap_fault(
    monkeypatch, _patched,
):
    """A broken deployed snapshot must fault, not advertise an empty catalogue.

    Asserts the CLIENT-VISIBLE outcome, not the internal exception: a bare
    re-raise would surface in Excel as an unformatted HTTP 500 "connection lost"
    carrying none of the diagnosis, which is loud but not diagnosable.
    """
    async def boom(*a, **kw):
        raise _status_error(409)

    monkeypatch.setattr(xs, "get_model_named_sets", boom)

    resp = await _discover()
    body = resp.body.decode()
    assert "Fault" in body
    assert "DEPLOYED_SNAPSHOT_INVALID" in body
    assert "Redeploy the model" in body
    # The empty-catalogue answer must NOT be what the client receives.
    assert "MDSCHEMA_SETS" not in body or "Fault" in body


async def test_named_set_discovery_returns_a_retryable_deployment_conflict(monkeypatch, _patched):
    from shared.schemas.domains.governance_advanced import NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL

    async def changed(*args, **kwargs):
        raise _status_error(409, json={"detail": NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL})

    monkeypatch.setattr(xs, "get_model_named_sets", changed)

    response = await _discover()
    assert response.status_code == 409
    fault = ET.fromstring(response.body).find(".//{*}faultstring")
    assert fault is not None and "Retry the request" in fault.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_type, restrictions_xml",
    [
        ("MDSCHEMA_SETS", ""),
        ("MDSCHEMA_KPIS", ""),
        ("MDSCHEMA_MEASURES", ""),
        ("MDSCHEMA_MEMBERS", "<DIMENSION_UNIQUE_NAME>[Measures]</DIMENSION_UNIQUE_NAME>"),
    ],
)
@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: _status_error(503),
        lambda: _status_error(500),
        lambda: httpx.ConnectError("connection refused"),
    ],
)
async def test_catalogue_service_failure_returns_metadata_unavailable_fault(
    monkeypatch, _patched, request_type, restrictions_xml, error_factory,
):
    """A catalogue-service outage must return the metadata-unavailable fault, not an empty rowset."""
    async def boom(*a, **kw):
        raise error_factory()

    monkeypatch.setattr(xs, "get_model_named_sets", boom)
    monkeypatch.setattr(xs, "get_model_kpis", boom)

    resp = await _discover(request_type=request_type, restrictions_xml=restrictions_xml)
    _assert_metadata_unavailable_fault(resp)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_type, expected_marker",
    [
        ("MDSCHEMA_SETS", b"Top Regions"),
        ("MDSCHEMA_KPIS", b"Revenue KPI"),
    ],
)
async def test_transient_catalogue_503_is_not_cached_and_recovers_on_retry(
    monkeypatch, _patched, request_type, expected_marker,
):
    """A transient 503 fails closed without poisoning the metadata cache."""
    calls = {"count": 0}

    async def resolve_with_version(catalog, tenant_slug, jwt_token):
        return "model-1", "proj-1", None, "v1"

    async def list_models(tenant_slug, jwt_token):
        return [{
            "id": "model-1",
            "project_id": "proj-1",
            "project_slug": "project",
            "slug": "model",
            "deployed_version_id": "v1",
            "trust_meta": {},
        }]

    async def freshness(*a, **kw):
        return {
            "model_id": "model-1",
            "model_slug": "model",
            "project_slug": "project",
            "status": "active",
            "deployed_version_id": "v1",
            "deploy_epoch": 1,
            "persona_slug": None,
            "kpi_fingerprint": "fp-1",
        }

    async def fetch_sets(*a, **kw):
        calls["count"] += 1
        if calls["count"] == 1:
            raise _status_error(503)
        return [{
            "name": "Top Regions",
            "expression": "{[Region].[Region].Members}",
            "certification_status": "certified",
        }]

    async def fetch_kpis(*a, **kw):
        calls["count"] += 1
        if calls["count"] == 1:
            raise _status_error(503)
        return [{
            "id": "k1",
            "name": "revenue_kpi",
            "display_name": "Revenue KPI",
            "expression": 'measure("Revenue")',
            "target_type": "static",
            "target_value": 100,
            "parent_kpi_id": None,
        }]

    monkeypatch.setattr(xs, "_resolve_model_id", resolve_with_version)
    monkeypatch.setattr(xs, "list_all_models_for_tenant", list_models)
    monkeypatch.setattr(xs, "get_kpi_catalogue_freshness", freshness)
    monkeypatch.setattr(xs, "get_model_named_sets", fetch_sets)
    monkeypatch.setattr(xs, "get_model_kpis", fetch_kpis)

    first = await _discover(request_type=request_type, catalog="acme__project__model")
    _assert_metadata_unavailable_fault(first)

    second = await _discover(request_type=request_type, catalog="acme__project__model")
    assert second.status_code == 200
    assert b"Fault" not in second.body
    assert expected_marker in second.body

    third = await _discover(request_type=request_type, catalog="acme__project__model")
    assert third.status_code == 200
    assert expected_marker in third.body
    assert calls["count"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("request_type", ["MDSCHEMA_SETS", "MDSCHEMA_KPIS"])
async def test_catalogue_service_401_propagates_for_reauthentication(
    monkeypatch, _patched, request_type,
):
    """A downstream 401 is not converted into an empty catalogue or availability fault."""
    async def unauthorized(*a, **kw):
        raise _status_error(401)

    monkeypatch.setattr(xs, "get_model_named_sets", unauthorized)
    monkeypatch.setattr(xs, "get_model_kpis", unauthorized)

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await _discover(request_type=request_type)
    assert exc_info.value.response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("request_type", ["MDSCHEMA_SETS", "MDSCHEMA_KPIS", "MDSCHEMA_MEASURES"])
async def test_schema_dmv_execute_propagates_metadata_unavailable_fault(
    monkeypatch, _patched, request_type,
):
    """Schema DMV statements return the same metadata-unavailable fault as Discover."""
    async def boom(*a, **kw):
        raise _status_error(503)

    monkeypatch.setattr(xs, "get_model_named_sets", boom)
    monkeypatch.setattr(xs, "get_model_kpis", boom)

    exec_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>SELECT * FROM $SYSTEM.{request_type}</Statement></Command>
      <Properties><PropertyList><Catalog>model_1</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""
    resp = await xs._handle_execute(
        xs._find_method(ET.fromstring(exec_xml)),
        tenant_slug="acme",
        jwt_token="tok",
        session_id="s1",
    )
    _assert_metadata_unavailable_fault(resp)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source", ["empty", "transient-http-error", "connect", "timeout", "authority", "row-rendering"],
)
async def test_discover_distinguishes_unavailable_authority_from_empty_catalogue(
    monkeypatch, _patched, source,
):
    from shared.semantic import mdx_set_hierarchies
    from shared.semantic.ts_mdx_parser import MDXParserUnavailableError

    first = "[Region].[Region].Members"
    second = "[Region].[Region].&[North]"
    if source == "row-rendering":
        parse_expression = mdx_set_hierarchies.parse_mdx_expression

        def parse_with_outage(expression):
            if expression.endswith(".&[North]"):
                raise MDXParserUnavailableError("Parser is unavailable")
            return parse_expression(expression)

        monkeypatch.setattr(mdx_set_hierarchies, "parse_mdx_expression", parse_with_outage)

    async def get_sets(*a, **kw):
        if source == "authority":
            raise _status_error(503)
        if source == "transient-http-error":
            raise _status_error(500)
        if source == "connect":
            raise httpx.ConnectError("connection refused")
        if source == "timeout":
            raise httpx.ReadTimeout("timed out")
        if source == "row-rendering":
            return [{"name": name, "expression": expression}
                    for name, expression in (("Regions", first), ("North", second))]
        return []

    monkeypatch.setattr(xs, "get_model_named_sets", get_sets)

    response = await _discover()
    assert response.status_code == 200
    root = ET.fromstring(response.body)
    fault = root.find(".//{*}faultstring")
    if source != "empty":
        assert fault is not None and "Retry the request" in fault.text
        assert response.headers["Retry-After"]
    else:
        assert fault is None
        assert not root.findall(".//{urn:schemas-microsoft-com:xml-analysis:rowset}row")


@pytest.mark.no_named_set_stub
@pytest.mark.parametrize("payload", [None, [{}], [{"name": "Customer Set", "expression": None}]])
async def test_discover_faults_on_an_incomplete_catalogue_response(monkeypatch, _patched, payload):
    from src import router_client

    async_client = httpx.AsyncClient

    def respond(request):
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(router_client.httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(respond), **kwargs,
    ))
    response = await _discover()
    fault = ET.fromstring(response.body).find(".//{*}faultstring")
    assert fault is not None and "Retry the request" in fault.text
    assert response.headers["Retry-After"]


@pytest.mark.asyncio
@pytest.mark.parametrize("request_type", ["MDSCHEMA_SETS", "MDSCHEMA_KPIS"])
async def test_every_discover_request_type_faults_on_the_409(
    monkeypatch, _patched, request_type,
):
    """The 409 is reachable from the named-set AND the KPI fetch."""
    async def boom(*a, **kw):
        raise _status_error(409)

    monkeypatch.setattr(xs, "get_model_named_sets", boom)
    monkeypatch.setattr(xs, "get_model_kpis", boom)

    resp = await _discover(request_type=request_type)
    body = resp.body.decode()
    assert "Fault" in body
    assert "DEPLOYED_SNAPSHOT_INVALID" in body


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403, 409])
async def test_execute_preserves_named_set_authority_refusals(monkeypatch, status_code):
    """Execute reports authentication, access and deployment failures from the catalogue owner."""
    # Bug-9979 skips the named-set service for statements that provably cannot
    # reference one.  Include a real saved-set reference so this test continues
    # to exercise the deployed-snapshot failure on the path where it matters.
    mdx = (
        "SELECT {[Measures].[Revenue]} ON COLUMNS, "
        "{[Saved Set]} ON ROWS FROM [modelx]"
    )
    exec_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{mdx}</Statement></Command>
      <Properties><PropertyList><Catalog>model_1</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "proj-1", None, None

    async def fake_meta(**kw):
        return (
            [{"id": "m1", "name": "Revenue", "default_agg": "sum"}],
            [{"id": "d1", "name": "Region", "source": "column"}],
            [],
        )

    async def boom(*a, **kw):
        if status_code == 403:
            raise _status_error(403, json={"detail": "This persona cannot use saved sets."})
        raise _status_error(status_code)

    async def fake_models(*a, **kw):
        # The statement names the model; the catalogue is its published identity.
        return [{"id": "model-1", "slug": "modelx"}]

    monkeypatch.setattr(xs, "_SLUG_BY_MODEL_ID", {})
    monkeypatch.setattr(xs, "list_all_models_for_tenant", fake_models)
    monkeypatch.setattr(xs, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xs, "_load_model_metadata_cached", fake_meta)
    monkeypatch.setattr(xs, "get_model_named_sets", boom)

    root = ET.fromstring(exec_xml)
    resp = await xs._handle_execute(
        xs._find_method(root), tenant_slug="acme", jwt_token="tok", session_id="s1",
    )

    fault = ET.fromstring(resp.body).findtext(".//{*}faultstring")
    assert fault is not None
    if status_code == 401:
        assert resp.status_code == 401
        assert resp.headers["www-authenticate"] == 'Basic realm="Analysis Services"'
    elif status_code == 403:
        assert resp.status_code == 403
        assert fault == "This persona cannot use saved sets."
    else:
        assert "DEPLOYED_SNAPSHOT_INVALID" in fault
        assert "Redeploy the model" in fault


@pytest.mark.asyncio
async def test_kpi_member_execution_faults_when_the_catalogue_is_unavailable(monkeypatch, _patched):
    """Bug-13686."""
    async def unavailable(*args, **kwargs):
        raise _status_error(503)

    async def slug(*args, **kwargs):
        return "modelx"

    monkeypatch.setattr(xs, "_resolve_model_slug", slug)
    monkeypatch.setattr(xs, "get_model_kpis", unavailable)
    method = ET.fromstring(
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis">'
        '<Command><Statement>SELECT FROM [modelx] WHERE (KPIStatus("Margin"))</Statement></Command>'
        '<Properties><PropertyList><Catalog>model_1</Catalog></PropertyList></Properties></Execute>'
    )
    response = await xs._handle_execute(method, "acme", "tok")
    _assert_metadata_unavailable_fault(response)
