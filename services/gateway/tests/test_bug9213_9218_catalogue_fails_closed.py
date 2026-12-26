"""Bug-9213 / Bug-9218 — a metadata FAILURE must never be served as an ABSENCE.

The gateway's catalogue builder answered every upstream failure by returning
less: an empty model list, a dropped project, a dropped model. Consumers then
reported the absence as fact, which produced two different user-visible lies
from one root cause:

  * Bug-9213 — a JDBC client connecting to a tenant got a catalogue with NO
    TABLES when the model-service errored. "This tenant has no models" is a
    silent lie; the client has no way to tell it from the truth.
  * Bug-9218 — a client naming a model got ``FATAL Unknown model`` for a model
    that exists and is deployed, because the project owning it failed to list.
    The reported asymmetry ("JDBC cannot open modell while the query-router
    BigQuery execute path works") is exactly this: the query-router resolves the
    model directly and never goes through these calls.

Both now raise ``ModelMetadataUnavailable`` and the connection reports a service
fault (SQLSTATE 57P03), which a BI user can act on.

Execution scope: isolated. Gate tier: T1 (fail-closed contract).
"""
from __future__ import annotations

import asyncio
import httpx
import pytest

from src import router_client
from src.jdbc.server import PGWireServer, _MetadataIncomplete
from src.router_client import ModelMetadataUnavailable

MODEL_ID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture(autouse=True)
def _clear_caches():
    router_client._reset_metadata_caches_for_tests()
    yield
    router_client._reset_metadata_caches_for_tests()


# ---------------------------------------------------------------------------
# Bug-9213 — the tenant-wide failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tenant_listing_failure_raises_instead_of_an_empty_catalogue(
    monkeypatch,
):
    """Pre-fix this returned twelve empty containers, so a browsing client was
    served a catalogue with no tables and no error."""

    async def _boom(tenant_slug, jwt_token):
        raise RuntimeError("model-service 500")

    monkeypatch.setattr(router_client, "list_all_models_for_tenant", _boom)

    with pytest.raises(ModelMetadataUnavailable):
        await router_client.fetch_model_metadata(None, "acme", "jwt")


@pytest.mark.asyncio
async def test_connection_setup_reports_a_service_fault_not_an_empty_catalogue(
    monkeypatch,
):
    """The user-visible half: report the fault, never serve a blank catalogue.

    The first catalogue statement returns a retryable 57P03 error after the
    connection has sent ReadyForQuery.
    """
    server = PGWireServer()
    server._tenant_slug = "acme"
    server._jwt_token = "jwt"
    server._model_id = None
    # Past the F-001-08 require-TLS gate, which is not what this test examines.
    server._tls_active = True

    async def _unavailable(*_a, **_kw):
        raise ModelMetadataUnavailable("model-service unreachable")

    monkeypatch.setattr("src.jdbc.server.fetch_model_metadata", _unavailable)

    written = bytearray()

    class _W:
        def write(self, data):
            written.extend(data)

        async def drain(self):
            return None

        def close(self):
            return None

        def get_extra_info(self, _name, default=None):
            return ("127.0.0.1", 55000)

    async def _authed(*_a, **_kw):
        return True

    monkeypatch.setattr(server, "_authenticate", _authed)
    monkeypatch.setattr(
        "src.jdbc.protocol.read_startup",
        _make_startup_reader({"database": "acme", "user": "u@acme.test"}),
    )

    # ``_run`` is the startup/auth/metadata sequence inside ``handle_client``;
    # driving it directly keeps the test on the seam under examination rather
    # than the per-IP admission governor.
    await server._run(_catalogue_query_reader(), _W())

    payload = bytes(written)
    assert b"57P03" in payload, "expected SQLSTATE 57P03 (retryable catalogue failure)"
    assert b"FATAL" not in payload
    assert b"Unknown model" not in payload, (
        "a metadata fault must not be reported as a missing model"
    )
    assert payload.find(b"Z") < payload.find(b"57P03"), (
        "the full metadata fan-out still ran under the client connection timer"
    )


# ---------------------------------------------------------------------------
# Bug-9218 — the per-project / per-model failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_degraded_listing_refuses_to_resolve_a_named_model(monkeypatch):
    """A dropped project makes a real model look absent. When ONE model was
    named, that ambiguity must be reported, not resolved as "unknown"."""

    async def _partial(tenant_slug, jwt_token):
        # The listing succeeded for one project and silently lost another.
        return [], ("p1",)

    monkeypatch.setattr(
        router_client, "_list_all_models_for_tenant_uncached", _partial
    )

    with pytest.raises(ModelMetadataUnavailable) as exc:
        await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    assert "incomplete" in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(("project", "refused"), [
    ("project1", False),  # another project failed: it cannot hold project1's model
    ("PROJECT2", True),   # the named project itself failed
    (None, True),         # no project named: any failed project may hold it
])
async def test_a_failed_project_refuses_only_lookups_it_could_answer(
    monkeypatch, project, refused,
):
    """Bug-11641: one project's failed listing must not refuse a JDBC lookup
    scoped to another project, at connection start or at metadata load."""
    model = {"id": MODEL_ID, "slug": "modely", "project_id": "p1",
             "project_slug": "project1", "deployed_version_id": None}

    async def _partial(_tenant_slug, _jwt_token):
        return [dict(model)], ("project2",)

    async def _no_fields(*_args, **_kwargs):
        return []

    monkeypatch.setattr(
        router_client, "_list_all_models_for_tenant_uncached", _partial
    )
    for name in ("get_model_dimensions", "get_model_measures", "get_model_personas", "get_model_kpis"):
        monkeypatch.setattr(router_client, name, _no_fields)

    async def _snapshot(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(router_client, "get_model_snapshot", _snapshot)
    server = PGWireServer()
    server._tenant_slug, server._jwt_token = "acme", "jwt"
    server._model_id, server._project_hint = "modely", project

    if refused:
        with pytest.raises(ModelMetadataUnavailable):
            await server._resolve_startup_model_hint()
        with pytest.raises(ModelMetadataUnavailable):
            await router_client.fetch_model_metadata(
                "modely", "acme", "jwt", project_slug=project, use_cache=False)
    else:
        assert await server._resolve_startup_model_hint() is True
        assert server._model_id == MODEL_ID
        await router_client.fetch_model_metadata(
            "modely", "acme", "jwt", project_slug=project, use_cache=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["router_client", "jdbc_startup"])
async def test_partial_listing_survives_concurrent_complete_listing(
    monkeypatch, caller,
):
    """Each named-model lookup must judge the listing it received (Bug-13210)."""
    partial_ready = asyncio.Event()
    complete_done = asyncio.Event()
    calls = 0
    original_listing = router_client.list_all_models_for_tenant

    async def _uncached(_tenant_slug, _jwt_token):
        nonlocal calls
        calls += 1
        return [], (("p1",) if calls == 1 else ())

    async def _interleaved(tenant_slug, jwt_token):
        listing = await original_listing(tenant_slug, jwt_token, use_cache=False)
        if listing.failed_projects:
            partial_ready.set()
            await complete_done.wait()
        return listing

    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", _uncached)
    if caller == "router_client":
        monkeypatch.setattr(router_client, "list_all_models_for_tenant", _interleaved)
        partial_request = asyncio.create_task(router_client.fetch_model_metadata(
            MODEL_ID, "acme", "jwt", project_slug="p1", use_cache=False,
        ))
    else:
        monkeypatch.setattr("src.jdbc.server.list_all_models_for_tenant", _interleaved)
        server = PGWireServer()
        server._tenant_slug, server._jwt_token = "acme", "jwt"
        server._model_id, server._project_hint = MODEL_ID, "p1"
        partial_request = asyncio.create_task(server._resolve_startup_model_hint())

    try:
        await partial_ready.wait()
        complete = await original_listing("acme", "jwt", use_cache=False)
        assert complete.failed_projects == ()
        complete_done.set()
        with pytest.raises(ModelMetadataUnavailable, match="incomplete") as exc:
            await partial_request
        assert "1 project(s)" in str(exc.value)
    finally:
        complete_done.set()


@pytest.mark.asyncio
async def test_named_model_metadata_failure_survives_per_model_cleanup(monkeypatch):
    """Bug-9218: a dimensions/measures failure must not be swallowed by the
    per-model cleanup catch and reported as ``Unknown model``."""

    async def _complete(_tenant_slug, _jwt_token):
        return [
            {
                "id": MODEL_ID,
                "slug": "modely",
                "project_id": "p1",
                "project_slug": "project1",
                "deployed_version_id": None,
            }
        ], ()

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("dimensions service unavailable")

    monkeypatch.setattr(
        router_client, "_list_all_models_for_tenant_uncached", _complete
    )
    monkeypatch.setattr(router_client, "get_model_dimensions", _boom)

    with pytest.raises(ModelMetadataUnavailable) as exc:
        await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    assert "could not be fetched" in str(exc.value)


@pytest.mark.asyncio
async def test_a_failed_project_refuses_unscoped_discovery(monkeypatch):
    """A workspace listing must not report a missing project as empty."""

    async def _partial(tenant_slug, jwt_token):
        return [], ("p1",)

    monkeypatch.setattr(
        router_client, "_list_all_models_for_tenant_uncached", _partial
    )

    with pytest.raises(ModelMetadataUnavailable, match="incomplete"):
        await router_client.fetch_model_metadata(None, "acme", "jwt")


@pytest.mark.asyncio
async def test_a_complete_listing_that_finds_no_model_is_not_a_fault(monkeypatch):
    """The genuine "no such model" case must still be a plain empty result, so
    the connection can report ``Unknown model`` honestly."""

    async def _complete(tenant_slug, jwt_token):
        return [], ()

    monkeypatch.setattr(
        router_client, "_list_all_models_for_tenant_uncached", _complete
    )

    result = await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    assert result[0] == []


# ---------------------------------------------------------------------------
# Test scaffolding
# ---------------------------------------------------------------------------


def _catalogue_query_reader():
    """A client that sends one catalogue statement (a table listing)."""
    import struct

    reader = asyncio.StreamReader()
    body = b"SELECT relname FROM pg_catalog.pg_class\x00"
    reader.feed_data(b"Q" + struct.pack("!I", len(body) + 4) + body)
    reader.feed_data(b"X" + struct.pack("!I", 4))
    reader.feed_eof()
    return reader


def _make_startup_reader(params):
    async def _read_startup(_reader):
        return {"type": "startup", "params": params}

    return _read_startup


@pytest.mark.asyncio
async def test_a_user_without_a_persona_reads_the_reason_not_an_outage(monkeypatch):
    """Bug-19524: the router's refusal reaches the JDBC user in its own words;
    "Retry shortly" would send the user in circles."""
    reason = "This model requires a persona. Ask a modeller to assign you one."

    other_id = "22222222-2222-2222-2222-222222222222"
    ids = [MODEL_ID]
    error_code = "PERSONA_ASSIGNMENT_REQUIRED"

    async def _models(_tenant_slug, _jwt_token):
        return [{
            "id": model_id, "slug": f"model{number}", "project_id": "p1",
            "project_slug": "project1", "deployed_version_id": "v1",
        } for number, model_id in enumerate(ids)], ()

    async def _empty(*_args, **_kwargs):
        return []

    def _services(request):
        if other_id in request.url.path and request.url.path.endswith("/kpis"):
            return httpx.Response(200, json=[])
        if other_id in request.url.path:
            return httpx.Response(200, json={
                "named_queries": [], "withdrawn_named_queries": {}, "deployed_version_id": "v1",
            })
        return httpx.Response(status, json={"detail": {
            "error_code": error_code, "message": reason,
        }})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", _models)
    monkeypatch.setattr(router_client, "get_model_personas", _empty)
    monkeypatch.setattr(
        router_client.httpx, "AsyncClient",
        lambda **kwargs: real_client(**{**kwargs, "transport": httpx.MockTransport(_services)}),
    )
    server = PGWireServer()
    server._tenant_slug, server._jwt_token = "acme", "jwt"

    # A connection to the one model, then to a workspace that has only this model.
    for server._model_id in (MODEL_ID, None):
        for status, sqlstate in ((403, "42501"), (503, "57P03")):
            with pytest.raises(_MetadataIncomplete) as refused:
                await server._load_metadata(None)
            assert refused.value.sqlstate == sqlstate
            assert (str(refused.value) == reason) is (status == 403)

    # Bug-19528: the workspace still lists the models that the user may use.
    ids.append(other_id)
    status = 403
    monkeypatch.setattr(server, "_start_column_warmup", lambda: None)
    assert await server._load_metadata(None) is True
    assert server._model_names == ["model1"]
    for status, error_code in ((503, "PERSONA_ASSIGNMENT_REQUIRED"), (403, "OTHER")):
        with pytest.raises(_MetadataIncomplete) as outage:
            await server._load_metadata(None)
        assert outage.value.sqlstate == "57P03"


@pytest.mark.asyncio
@pytest.mark.parametrize("remembered", ["the deleted model", "no model"])
async def test_a_model_created_again_under_its_name_is_served(monkeypatch, remembered):
    """The remembered listing is up to 30 seconds old; the name must reach the
    model that has it now, not the deleted one and not "Unknown model"."""
    new_id = "22222222-2222-2222-2222-222222222222"

    def _row(model_id):
        return {"id": model_id, "slug": "sales", "project_id": f"p-{model_id}",
                "project_slug": "project1", "deployed_version_id": "v1"}

    current = [_row(MODEL_ID)] if remembered == "the deleted model" else []

    async def _models(_tenant_slug, _jwt_token):
        return [dict(row) for row in current], ()

    async def _metadata(model_id, *_args, **_kwargs):
        names = ["sales"] if model_id == new_id else []
        return (names, {n: [] for n in names}, {n: model_id for n in names}, {}, {},
                {n: None for n in names}, {}, {n: n for n in names}, {}, {}, set(),
                {n: "project1" for n in names}, {})

    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", _models)
    monkeypatch.setattr("src.jdbc.server.fetch_model_metadata", _metadata)
    await router_client.list_all_models_for_tenant("acme", "jwt")
    current[:] = [_row(new_id)]

    server = PGWireServer()
    monkeypatch.setattr(server, "_start_column_warmup", lambda: None)
    server._tenant_slug, server._jwt_token = "acme", "jwt"
    server._model_id, server._project_hint = "sales", "project1"
    assert await server._resolve_startup_model_hint() is True
    assert await server._load_metadata(None) is True
    assert (server._model_id, server._cls_project_id) == (new_id, f"p-{new_id}")
    assert server._model_names == ["sales"]
