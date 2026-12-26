"""Bug-6628: XMLA metadata fetches must forward persona_id so multi-persona
users do not trip resolve_effective_persona's 403.

Same shape as Bug-6263 (named sets): the gateway resolves the persona from the
catalog name and forwards the persona_id as a query parameter to the
model-service metadata endpoints (measures, dimensions, hierarchies). Without
it, multi-persona users see an empty XMLA catalogue because the 403 is
swallowed into empty lists.

This test pins:
  1. persona_id forwarded as query param on measures/dimensions/hierarchies
  2. No persona -> no persona query param (base business catalog)
  3. 403 from model-service is NOT swallowed — propagated for XMLA fault
"""
from __future__ import annotations

import pytest
from contextlib import asynccontextmanager

import httpx

import src.router_client as rc


class _FakeResp:
    def __init__(self, payload=None, status_code=200):
        self._payload = payload or []
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            response = httpx.Response(
                status_code=self.status_code,
                request=httpx.Request("GET", "http://fake"),
            )
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=response.request,
                response=response,
            )

    def json(self):
        return self._payload


class _FakeClient:
    """Captures the params passed to .get and returns a canned payload."""

    captured: dict = {}
    _response: _FakeResp | None = None

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None, params=None):
        _FakeClient.captured = {"url": url, "params": params}
        if _FakeClient._response is not None:
            return _FakeClient._response
        return _FakeResp([{"name": "Revenue"}])


@pytest.fixture(autouse=True)
def _patch_httpx(monkeypatch):
    _FakeClient.captured = {}
    _FakeClient._response = None
    monkeypatch.setattr(rc.httpx, "AsyncClient", _FakeClient)


# --- measures ---

@pytest.mark.asyncio
async def test_measures_persona_forwarded():
    await rc.get_model_measures(
        "m1", "acme", "jwt", project_id="p1", persona_id="persona-abc",
    )
    assert _FakeClient.captured["params"] == {"deployed_only": "true", "persona_id": "persona-abc"}


@pytest.mark.asyncio
async def test_measures_no_persona_no_param():
    await rc.get_model_measures("m1", "acme", "jwt", project_id="p1")
    assert _FakeClient.captured["params"] == {"deployed_only": "true"}


# --- dimensions ---

@pytest.mark.asyncio
async def test_dimensions_persona_forwarded():
    await rc.get_model_dimensions(
        "m1", "acme", "jwt", project_id="p1", persona_id="persona-xyz",
    )
    assert _FakeClient.captured["params"] == {"deployed_only": "true", "persona_id": "persona-xyz"}


@pytest.mark.asyncio
async def test_dimensions_no_persona_no_param():
    await rc.get_model_dimensions("m1", "acme", "jwt", project_id="p1")
    assert _FakeClient.captured["params"] == {"deployed_only": "true"}


# --- hierarchies ---

@pytest.mark.asyncio
async def test_hierarchies_persona_forwarded():
    await rc.get_model_hierarchies(
        "m1", "acme", "jwt", project_id="p1",
        include_details=False, persona_id="persona-tech",
    )
    assert _FakeClient.captured["params"] == {"deployed_only": "true", "persona_id": "persona-tech"}


@pytest.mark.asyncio
async def test_hierarchies_no_persona_no_param():
    await rc.get_model_hierarchies(
        "m1", "acme", "jwt", project_id="p1", include_details=False,
    )
    assert _FakeClient.captured["params"] == {"deployed_only": "true"}


# --- Bug-6800 / 6801(a): persona_id forwarded on the read that carries the levels ---


class _RecordingClient:
    """Records EVERY .get call (url + params) so the detailed read can be
    asserted."""

    calls: list[dict] = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None, params=None):
        _RecordingClient.calls.append({"url": url, "params": params})
        # The list endpoint returns one hierarchy summary; the with-levels
        # endpoint returns every hierarchy with its full payload.
        if url.endswith("/hierarchies"):
            return _FakeResp([{"id": "hier-1", "name": "Calendar"}])
        return _FakeResp([{"id": "hier-1", "name": "Calendar", "levels": []}])


@pytest.mark.asyncio
async def test_hierarchy_detail_fetch_forwards_persona(monkeypatch):
    """Bug-6800 / Bug-6801(a): with include_details=True the detailed read
    must forward persona_id, or the detail's level list is NOT
    filtered to the persona's excluded levels — the gateway then advertises
    persona-denied levels (403 at Execute) and indexes expand_level into an
    unfiltered list that diverges from the model-service preview."""
    _RecordingClient.calls = []
    monkeypatch.setattr(rc.httpx, "AsyncClient", _RecordingClient)

    await rc.get_model_hierarchies(
        "m1", "acme", "jwt", project_id="p1",
        include_details=True, persona_id="persona-restricted",
    )

    detail_calls = [c for c in _RecordingClient.calls if c["url"].endswith("/hierarchies/with-levels")]
    assert detail_calls, "the detailed hierarchy read was never made"
    assert detail_calls[0]["params"] == {"deployed_only": "true", "persona_id": "persona-restricted"}, (
        "the hierarchy DETAIL fetch dropped persona_id, so persona-excluded "
        "levels are not filtered from the detailed level list (Bug-6801a)"
    )


@pytest.mark.asyncio
async def test_hierarchy_detail_fetch_no_persona_no_param(monkeypatch):
    """No persona -> the detailed read carries no persona param (business base)."""
    _RecordingClient.calls = []
    monkeypatch.setattr(rc.httpx, "AsyncClient", _RecordingClient)

    await rc.get_model_hierarchies(
        "m1", "acme", "jwt", project_id="p1", include_details=True,
    )

    detail_calls = [c for c in _RecordingClient.calls if c["url"].endswith("/hierarchies/with-levels")]
    assert detail_calls, "the detailed hierarchy read was never made"
    assert detail_calls[0]["params"] == {"deployed_only": "true"}


# --- 403 not swallowed ---

@pytest.mark.asyncio
async def test_measures_403_propagates():
    _FakeClient._response = _FakeResp(status_code=403)
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await rc.get_model_measures(
            "m1", "acme", "jwt", project_id="p1", persona_id="persona-abc",
        )
    assert exc_info.value.response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.no_field_surface_stub
async def test_native_group_scope_reaches_existing_http_owners(monkeypatch):
    """Transport, not a mocked permission answer: assert actual HTTP payloads."""
    calls = []

    class Client(_FakeClient):
        async def get(self, url, headers=None, params=None):
            calls.append(("GET", url, params or {}, None, headers))
            if url.endswith("/field-surface"):
                return _FakeResp({
                    "measures": ["revenue"], "dimensions": ["region"],
                    "hierarchies": [], "hidden_measures": [], "hidden_dimensions": [], "deployed_version_id": params["expected_deployed_version_id"],
                })
            if url.endswith("/named-objects"):
                return _FakeResp({"named_queries": [{"name": "Approved query"}]})
            if url.endswith("/hierarchies"):
                return _FakeResp([{"id": "calendar"}])
            return _FakeResp([])

        async def post(self, url, json=None, headers=None, params=None):
            calls.append(("POST", url, params or {}, json or {}, headers))
            return httpx.Response(200, request=httpx.Request("POST", url), json={"columns": ["value"], "rows": [[17]], "results": []})

        @asynccontextmanager
        async def stream(self, method, url, json=None, headers=None):
            assert method == "POST"
            yield await self.post(url, json=json, headers=headers)

    monkeypatch.setattr(rc.httpx, "AsyncClient", Client)
    scope = {
        "model_id": "home", "persona_id": "persona-home", "fact_group_id": "group-home",
        "model_personas": {"home": "persona-home", "foreign": "persona-foreign"},
        "model_fact_groups": {"foreign": "group-foreign"},
        "deployed_versions": {"home": "version-home", "foreign": "version-foreign"},
    }
    token = rc.xmla_query_scope.set(scope)
    try:
        await rc.get_model_measures("home", "acme", "jwt", project_id="project", persona_id="persona-home")
        await rc.get_model_dimensions("home", "acme", "jwt", project_id="project", persona_id="persona-home")
        await rc.get_model_hierarchies("home", "acme", "jwt", project_id="project", persona_id="persona-home")
        await rc.get_model_kpis("home", "acme", "jwt", project_id="project", persona_id="persona-home")
        await rc.get_model_named_sets("home", "acme", "jwt", project_id="project", persona_id="persona-home")
        await rc.get_hierarchy_preview("home", "calendar", "acme", "jwt", project_id="project", persona_id="persona-home")
        await rc.get_model_field_surface("home", "jwt", persona_id="persona-home", deployed_version_id="version-home")
        assert await rc.persona_visible_named_queries("home", "jwt", "persona-home") == {"approved query"}
        await rc.evaluate_kpi_governed("kpi", "home", "project", "acme", "jwt", persona_id="persona-home")
        await rc.evaluate_kpi_batch(["kpi"], "home", "project", "acme", "jwt", persona_id="persona-home")
        variables = {"app.region": "EU"}
        result = await rc.execute_query(
            "home", "select", "acme", "jwt", persona_id="persona-home", session_vars=variables,
        )
        assert result["rows"] == [[17]]
        await rc.get_dimension_members(
            "home", "region", "acme", "jwt", persona_id="persona-home",
            execution_context=True, session_vars=variables,
        )
        await rc.execute_drill_through("measure", [], "jwt", persona_id="persona-home", session_vars=variables)
        await rc.execute_query("foreign", "select", "acme", "jwt", persona_id="persona-foreign")
    finally:
        rc.xmla_query_scope.reset(token)

    for method, url, params, body, headers in calls:
        if url.endswith(("/execute", "/discover/members", "/drill-through")):
            assert body["fact_group_id"] == ("group-foreign" if body.get("model_id") == "foreign" else "group-home")
            assert body["model_fact_groups"] == {"foreign": "group-foreign"}
            assert body["model_personas"] == scope["model_personas"]
            if body.get("model_id") != "foreign":
                assert body["session_vars"] == variables
                assert body["expected_deployed_version_id"] == "version-home"
        else:
            assert params["fact_group_id"] == "group-home"
            assert params["model_fact_group"] == ["foreign:group-foreign"]
            assert params["model_persona"] == ["home:persona-home", "foreign:persona-foreign"]
            assert params["expected_deployed_version_id"] == "version-home"
        assert headers["Authorization"] == "Bearer jwt"
    assert calls and rc.xmla_query_scope.get() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400, 403, 404, 409, 503])
@pytest.mark.parametrize("scoped", [False, True])
async def test_member_owner_refusal_is_not_cached_empty_success(monkeypatch, status, scoped):
    empty = {"members": [], "levels": []}
    _FakeClient._response = _FakeResp(empty, status_code=status)

    class Client(_FakeClient):
        async def post(self, *args, **kwargs):
            return self._response

    monkeypatch.setattr(rc.httpx, "AsyncClient", Client)
    token = rc.xmla_query_scope.set({"model_id": "m1", "fact_group_id": "group"} if scoped else {})
    try:
        if status == 200:
            assert await rc.get_dimension_members("m1", "region", "acme", "jwt") == empty
        else:
            with pytest.raises(httpx.HTTPStatusError) as exc:
                await rc.get_dimension_members("m1", "region", "acme", "jwt")
            assert exc.value.response.status_code == status
    finally:
        rc.xmla_query_scope.reset(token)
