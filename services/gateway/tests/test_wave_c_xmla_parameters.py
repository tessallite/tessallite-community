"""Wave C #11 — declared model parameters via the scalar XMLA <Parameters> form.

An XMLA Execute <Parameters> block maps to the existing session_vars app.<name>
resolver. Every query generated for one Execute carries the SAME mapping through a
single wrapper, so a new sub-query branch cannot omit it. Duplicate / malformed /
table-valued / expression-valued / undeclared parameters fault as a SOAP client
fault. User values never enter the MDX text.
"""
from __future__ import annotations

import json
import re
import inspect

import pytest
from defusedxml import ElementTree as ET

from src.dax import xmla_server as xs


# ---------------------------------------------------------------------------
# _parse_xmla_parameters — scalar parse + rejection matrix
# ---------------------------------------------------------------------------

def _method(parameters_xml: str):
    envelope = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        '<soap:Body>'
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis">'
        '<Command><Statement>SELECT {[Measures].[amount]} ON COLUMNS FROM [m]</Statement></Command>'
        '<Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>'
        f'{parameters_xml}'
        '</Execute></soap:Body></soap:Envelope>'
    )
    return xs._find_method(ET.fromstring(envelope))


def _params(*pairs: tuple[str, str]) -> str:
    body = "".join(
        f"<Parameter><Name>{n}</Name><Value>{v}</Value></Parameter>" for n, v in pairs
    )
    return f"<Parameters>{body}</Parameters>"


def test_no_parameters_block_returns_empty():
    assert xs._parse_xmla_parameters(_method("")) == {}


def test_scalar_parameters_parsed_and_canonicalised():
    got = xs._parse_xmla_parameters(_method(_params(("Region", "EMEA"), ("@Year", "2025"))))
    assert got == {"region": "EMEA", "year": "2025"}


def test_json_multi_value_is_carried_as_text():
    # The resolver decodes JSON multi-value by declared param_type; the gateway
    # only carries the scalar text.
    got = xs._parse_xmla_parameters(_method(_params(("City", '["Paris","Lyon"]'))))
    assert got == {"city": '["Paris","Lyon"]'}


def test_duplicate_parameter_is_rejected():
    dup = _params(("Region", "EMEA"), ("@region", "APAC"))
    with pytest.raises(ValueError, match="more than once"):
        xs._parse_xmla_parameters(_method(dup))


def test_missing_name_is_rejected():
    xml = "<Parameters><Parameter><Value>x</Value></Parameter></Parameters>"
    with pytest.raises(ValueError, match="missing its <Name>"):
        xs._parse_xmla_parameters(_method(xml))


def test_multiple_values_is_rejected():
    xml = (
        "<Parameters><Parameter><Name>Region</Name>"
        "<Value>A</Value><Value>B</Value></Parameter></Parameters>"
    )
    with pytest.raises(ValueError, match="exactly one <Value>"):
        xs._parse_xmla_parameters(_method(xml))


def test_table_valued_parameter_is_rejected():
    # A <Value> with element children is a table/rowset-valued parameter.
    xml = (
        "<Parameters><Parameter><Name>Region</Name>"
        "<Value><row><c>A</c></row></Value></Parameter></Parameters>"
    )
    with pytest.raises(ValueError, match="not a scalar"):
        xs._parse_xmla_parameters(_method(xml))


# ---------------------------------------------------------------------------
# _handle_execute — declared → session_vars; undeclared → SOAP client fault
# ---------------------------------------------------------------------------

def _owner_admits(declared, supplied):
    """Fixture for the model-service admission response; model policy is tested there."""
    known = {p["name"].lstrip("@").strip().lower() for p in declared}
    unknown = sorted(set(supplied) - known)
    if unknown:
        raise xs.ModelParameterAdmissionError("Unknown model parameter(s): " + ", ".join(unknown))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 422, 503])
async def test_model_parameter_transport_preserves_the_owner_verdict(monkeypatch, status):
    """Bug-13229: only the owner rejects a declared-name request; transport failures stay failures."""
    import httpx
    from src import router_client

    requests = []

    def owner(request):
        requests.append(request)
        return httpx.Response(status, json=[] if status == 200 else {"detail": {
            "error_type": "undeclared_model_parameter", "message": "Unknown model parameter(s): absent",
        }})

    actual_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: actual_client(transport=httpx.MockTransport(owner), **kw))
    if status == 200:
        assert await router_client.get_model_parameters("m", "tenant", "token", project_id="p", supplied_names=["region"]) == []
    else:
        error = router_client.ModelParameterAdmissionError if status == 422 else httpx.HTTPStatusError
        with pytest.raises(error):
            await router_client.get_model_parameters("m", "tenant", "token", project_id="p", supplied_names=["absent"])
    assert requests[0].url.params.get_list("supplied_names") == ["region" if status == 200 else "absent"]
    assert requests[0].headers["authorization"] == "Bearer token"


def _patch(monkeypatch, declared, capture):
    async def _resolve_model_id(catalog, tenant_slug, jwt_token):
        xs._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def _meta(**kwargs):
        return ([{"id": "meas-1", "name": "amount"}], [], [])

    async def _named_sets(*a, **kw):
        return []

    async def _get_params(*a, **kw):
        _owner_admits(declared, kw.get("supplied_names", []))
        return declared

    def _stmt_to_sql(*a, **kw):
        return "SELECT 1", "jdbc"

    async def _exec(**kwargs):
        capture.append(kwargs.get("session_vars"))
        return {"columns": ["amount"], "rows": [{"amount": 1}]}

    monkeypatch.setattr(xs, "_resolve_model_id", _resolve_model_id)
    monkeypatch.setattr(xs, "_load_model_metadata_cached", _meta)
    monkeypatch.setattr(xs, "get_model_named_sets", _named_sets)
    monkeypatch.setattr(xs, "get_model_parameters", _get_params)
    monkeypatch.setattr(xs, "_statement_to_sql", _stmt_to_sql)
    monkeypatch.setattr(xs, "execute_query", _exec)


@pytest.mark.asyncio
async def test_declared_parameter_reaches_execute_as_session_var(monkeypatch):
    capture: list = []
    _patch(monkeypatch, [{"name": "@Region", "param_type": "string"}], capture)
    resp = await xs._handle_execute(
        _method(_params(("Region", "EMEA"))),
        tenant_slug="demo", jwt_token="tok", session_id="sid-p1",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    assert "Fault" not in body, body
    # The generated query carried the parameter as app.region.
    assert capture and capture[0] == {"app.region": "EMEA"}


@pytest.mark.asyncio
async def test_member_reads_keep_the_parameterized_execute_on_its_publication(monkeypatch, serve_live_xmla_model):
    """Bug-17779: nested member queries share the outer Execute's admission."""
    from modely_excel_support import CATALOG, FactRouter, install_modely, parse_dataset

    router = FactRouter([{'country_code': 'AE', 'base_amount': 20.0},
                         {'country_code': 'GB', 'base_amount': 40.0}])
    install_modely(monkeypatch, router)
    capture = []
    published = "v1"
    publish_after_admission = False

    async def resolve(*_args):
        return "model-1", "project-1", None, published

    async def declared(*_args, **_kwargs):
        nonlocal published
        _owner_admits([{"name": "region"}], _kwargs.get("supplied_names", []))
        if publish_after_admission:
            published = "v2"
        return [{'name': 'region', 'param_type': 'string'}]

    async def execute(**kwargs):
        capture.append(kwargs.get('session_vars'))
        return await router(**kwargs)

    monkeypatch.setattr(xs, 'get_model_parameters', declared)
    monkeypatch.setattr(xs, 'execute_query', execute)
    monkeypatch.setattr(xs, '_resolve_model_id', resolve)
    serve_live_xmla_model(lambda: published)
    statement = ('SELECT {[Measures].[base_amount]} ON 0, '
                 'Head([Dimensions].[country_code].[country_code].Members,1) ON 1 FROM [modely]')

    async def answer(parameter):
        method = _method(_params((parameter, 'EMEA')))
        for node in method.iter():
            if node.tag.rsplit('}', 1)[-1] == 'Statement':
                node.text = statement
            if node.tag.rsplit('}', 1)[-1] == 'Catalog':
                node.text = CATALOG
        return await xs._handle_execute(method, tenant_slug='acme-demo', jwt_token='tok', session_id='sid-p2')

    response = await answer('Territory')
    body = response.body.decode()
    assert xs.XMLA_CLIENT_FAULT_CODE in body, body
    assert 'Unknown model parameter' in body
    assert capture == [] and router.sql == []  # even the inner member read is refused
    control = parse_dataset((await answer('Region')).body.decode())
    assert control.fault is None
    assert control.grid() == [['20.0']]
    assert capture == [{'app.region': 'EMEA'}, {'app.region': 'EMEA'}]

    publish_after_admission = True
    fault = parse_dataset((await answer('Region')).body.decode())
    assert fault.fault and "The model deployment changed during XMLA Execute." in fault.fault
    assert len(capture) == 2


@pytest.mark.asyncio
async def test_no_parameters_leaves_session_vars_unset(monkeypatch):
    capture: list = []
    _patch(monkeypatch, [], capture)
    await xs._handle_execute(
        _method(""),
        tenant_slug="demo", jwt_token="tok", session_id="sid-p3",
    )
    assert capture == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["execute", "drillthrough", "kpi"])
async def test_parameterized_xmla_uses_one_published_version(monkeypatch, serve_live_xmla_model, kind):
    """Bug-17779: XMLA admission and each result-bearing route share one publication."""
    import httpx
    from src import router_client

    _patch(monkeypatch, [], [])
    monkeypatch.setattr(xs, "get_model_parameters", router_client.get_model_parameters)
    monkeypatch.setattr(xs, "execute_query", router_client.execute_query)
    published = "v1"
    deployments = {"v1": "region", "v2": "territory"}
    draft = "territory"
    republish_during_admission = False
    executed = []

    async def resolve(*args):
        xs._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, published

    async def kpis(*args, **kwargs):
        return [{"id": "kpi", "name": "sales", "value_measure_id": "meas-1"}]

    async def last_update(*args):
        return ""

    def services(request):
        nonlocal published
        if request.url.path.endswith("/parameters"):
            expected = request.url.params.get("expected_deployed_version_id")
            if expected and expected != published:
                return httpx.Response(409, json={"detail": "The model deployment changed."})
            name = deployments[expected] if expected else draft
            supplied, = request.url.params.get_list("supplied_names")
            if supplied != name:
                return httpx.Response(422, json={"detail": {
                    "error_type": "undeclared_model_parameter",
                    "message": f"Unknown model parameter: {supplied}",
                }})
            if republish_during_admission:
                published = "v2"
            return httpx.Response(200, json=[{"name": name}])

        assert request.url.path.endswith(("/execute", "/drill-through", "/evaluate"))
        body = json.loads(request.content)
        expected = body.get("expected_deployed_version_id") or request.url.params.get("expected_deployed_version_id")
        if expected != published:
            return httpx.Response(409, json={"detail": "The model deployment changed."})
        name = deployments[published]
        assert body["session_vars"] == {f"app.{name}": "EMEA"}
        executed.append(published)
        if request.url.path.endswith("/evaluate"):
            return httpx.Response(200, json={"value": 1})
        response = (
            {"columns": ["order_id"], "rows": [{"order_id": 1}], "page": {"has_more": False}}
            if request.url.path.endswith("/drill-through")
            else {"columns": ["amount"], "rows": [{"amount": 1}]}
        )
        return httpx.Response(200, json={**response, "executed_deployed_version_id": published})

    monkeypatch.setattr(xs, "_resolve_model_id", resolve)
    serve_live_xmla_model(lambda: published)
    monkeypatch.setattr(xs, "get_model_kpis", kpis)
    monkeypatch.setattr(xs, "_cube_last_data_update", last_update)
    actual_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: actual_client(
        transport=httpx.MockTransport(services), **kw,
    ))

    async def answer(name):
        make_method = _drill_method if kind == "drillthrough" else _method
        method = make_method(_params((name, "EMEA")))
        if kind == "kpi":
            for node in method.iter():
                if node.tag.rsplit("}", 1)[-1] == "Statement":
                    node.text = 'SELECT FROM [m] WHERE (KPIValue("sales"))'
        response = await xs._handle_execute(method, "parameter-publication-test", "token")
        return response.body.decode()

    assert "Fault" not in await answer("Region")
    assert "Unknown model parameter" in await answer("Territory")
    assert executed == ["v1"]

    republish_during_admission = True
    assert "The model deployment changed." in await answer("Region")
    assert executed == ["v1"]

    republish_during_admission = False
    assert "Unknown model parameter" in await answer("Region")
    assert "Fault" not in await answer("Territory")
    assert executed == ["v1", "v2"]


# ---------------------------------------------------------------------------
# Structural guard: every generated query in _handle_execute goes through the
# single _execute_query wrapper — a new branch cannot use bare execute_query().
# ---------------------------------------------------------------------------

def test_all_sub_queries_use_the_single_wrapper():
    src = inspect.getsource(xs._handle_execute_body)
    # The parameter funnel delegates to the deployment-checked physical owner.
    # A new direct source call or a second delegate would bypass that funnel.
    bare = re.findall(r"(?<![_\w])execute_query\(", src)
    assert bare == [], f"source call outside the deployment owner: {len(bare)}"
    delegated = re.findall(r"(?<![\w])_execute_deployed_query\(", src)
    assert len(delegated) == 1, f"unexpected deployment delegates: {len(delegated)}"
    physical = re.findall(r"(?<![_\w])execute_query\(", inspect.getsource(xs._execute_deployed_query))
    assert len(physical) == 1, f"unexpected physical source calls: {len(physical)}"


# ---------------------------------------------------------------------------
# B1 (T3 challenger) — decision #11 on the DRILLTHROUGH result-bearing path.
#
# A DRILLTHROUGH Execute is result-bearing exactly like a SELECT, so its detail
# query MUST be scoped by the Execute's declared <Parameters> (app.<name> →
# value), and a malformed / duplicate / undeclared / table-valued <Parameters>
# on a DRILLTHROUGH Execute MUST FAULT with a SOAP client fault, never be
# silently ignored. Before the B1 fix, _handle_execute BUILT AND RETURNED the
# DRILLTHROUGH ExecuteResponse BEFORE the #11 parameter parse ran, so a
# parameterised drill ran UNSCOPED and a bad <Parameters> on a drill was dropped.
# These tests drive the whole _handle_execute path and fail against pre-fix code.
# ---------------------------------------------------------------------------

def _drill_method(parameters_xml: str):
    envelope = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        '<soap:Body>'
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis">'
        '<Command><Statement>'
        'DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [m]'
        '</Statement></Command>'
        '<Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>'
        f'{parameters_xml}'
        '</Execute></soap:Body></soap:Envelope>'
    )
    return xs._find_method(ET.fromstring(envelope))


def _patch_drill(monkeypatch, declared, capture):
    """Patch the gateway Execute path so a DRILLTHROUGH reaches the router-client
    drill call; capture the session_vars the drill query is scoped by."""
    from src.dax import drillthrough_handler as dth

    async def _resolve_model_id(catalog, tenant_slug, jwt_token):
        xs._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def _meta(**kwargs):
        return ([{"id": "meas-1", "name": "amount"}], [], [])

    async def _named_sets(*a, **kw):
        return []

    async def _get_params(*a, **kw):
        _owner_admits(declared, kw.get("supplied_names", []))
        return declared

    async def _drill_through(measure_id, grouping_levels, jwt_token, **kwargs):
        capture.append(kwargs.get("session_vars"))
        return {
            "columns": ["order_id"],
            "rows": [{"order_id": "1"}],
            "page": {"has_more": False},
            "hierarchy_path": [],
        }

    monkeypatch.setattr(xs, "_resolve_model_id", _resolve_model_id)
    monkeypatch.setattr(xs, "_load_model_metadata_cached", _meta)
    monkeypatch.setattr(xs, "get_model_named_sets", _named_sets)
    monkeypatch.setattr(xs, "get_model_parameters", _get_params)
    # The router-client drill calls are module-level names on drillthrough_handler.
    monkeypatch.setattr(dth, "execute_drill_through", _drill_through)


@pytest.mark.asyncio
async def test_b1_drillthrough_declared_parameter_reaches_drill_query(monkeypatch):
    # decision #11 + DRILLTHROUGH: a declared <Parameters> on a DRILLTHROUGH
    # Execute must scope the drill detail query as app.<name> session_vars.
    capture: list = []
    _patch_drill(monkeypatch, [{"name": "@Region", "param_type": "string"}], capture)
    resp = await xs._handle_execute(
        _drill_method(_params(("Region", "EMEA"))),
        tenant_slug="demo", jwt_token="tok", session_id="sid-b1a",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    assert "Fault" not in body, body
    # The drill query was scoped by the parameter as app.region — pre-fix this
    # was None because the drill branch returned before the #11 parse.
    assert capture and capture[0] == {"app.region": "EMEA"}, capture


@pytest.mark.asyncio
async def test_b1_drillthrough_undeclared_parameter_faults(monkeypatch):
    # decision #11 + DRILLTHROUGH: an UNDECLARED <Parameters> on a DRILLTHROUGH
    # Execute must fault (SOAP client fault), not be silently ignored, and the
    # drill query must never run.
    capture: list = []
    _patch_drill(monkeypatch, [{"name": "@Region", "param_type": "string"}], capture)
    resp = await xs._handle_execute(
        _drill_method(_params(("Territory", "EMEA"))),  # not declared
        tenant_slug="demo", jwt_token="tok", session_id="sid-b1b",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    assert xs.XMLA_CLIENT_FAULT_CODE in body, body
    assert "Unknown model parameter" in body, body
    assert not capture, "drill query must not run when parameters are rejected"


@pytest.mark.asyncio
async def test_b1_drillthrough_malformed_parameter_faults(monkeypatch):
    # decision #11 + DRILLTHROUGH: a MALFORMED (duplicate) <Parameters> on a
    # DRILLTHROUGH Execute must fault with a SOAP client fault before the drill.
    capture: list = []
    _patch_drill(monkeypatch, [{"name": "@Region", "param_type": "string"}], capture)
    dup = _params(("Region", "EMEA"), ("@region", "APAC"))
    resp = await xs._handle_execute(
        _drill_method(dup),
        tenant_slug="demo", jwt_token="tok", session_id="sid-b1c",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    assert xs.XMLA_CLIENT_FAULT_CODE in body, body
    assert "more than once" in body, body
    assert not capture, "drill query must not run when parameters are malformed"
