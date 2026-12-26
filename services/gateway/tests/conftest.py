"""
Shared fixtures for gateway tests.

sys.path configured via [tool.pytest.ini_options] pythonpath in pyproject.toml:
  - "."  → tessallite/services/gateway/   (enables "from src.xxx import")
  - "../../" → tessallite/               (NOT used by gateway tests — no shared DB models needed)
"""
import sys
from pathlib import Path

import pytest
from shared.config.fastapi_drift import check_fastapi_version_drift
from shared.tests.deploy_fixtures import deploy_bytecode_cache  # noqa: F401
from shared.tests.schema_setup import tenant_schema_pool  # noqa: F401

check_fastapi_version_drift()

# Judge the real-PostgreSQL tier separately from protocol unit tests.
sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from suite_gate import register_tier_gate  # noqa: E402


def pytest_configure(config):
    register_tier_gate(config, "tessallite-gateway-db-suite-gate")
    register_tier_gate(config, "tessallite-gateway-postgres-suite-gate")


@pytest.fixture(autouse=True)
def _fixture_router_field_surface(request, monkeypatch):
    """Lane 15.2: old protocol tests use synthetic metadata and no router.

    Supply a complete bind verdict for those unrelated tests so their actual
    XMLA/JDBC behavior still runs. Field-visibility tests override this with
    specific ids; `no_field_surface_stub` tests exercise the HTTP boundary.
    This replaces the gateway's deleted per-object visibility fixtures.
    """
    if request.node.get_closest_marker("no_field_surface_stub"):
        return
    from src import router_client
    from src.dax import xmla_server

    class AllFixtureIds:
        def __contains__(self, _value):
            return True

        # Set algebra over "every id": nothing lies outside it, and adding ids keeps it whole.
        def __rsub__(self, _other):
            return set()

        def __or__(self, _other):
            return self

        __ror__ = __or__

    async def surface(*_args, include_jdbc_fields=False, **_kwargs):
        result = {kind: AllFixtureIds() for kind in ("measures", "dimensions", "hierarchies")}
        if include_jdbc_fields:
            result["jdbc_fields"] = {"measures": [], "dimensions": []}
        return result

    monkeypatch.setattr(router_client, "get_model_field_surface", surface)
    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)


@pytest.fixture(autouse=True)
def _local_dev_transport_posture(monkeypatch):
    """The gateway test suite runs as a LOCAL-DEV posture (Wave C #2).

    TLS is required by default and ``start_jdbc_server`` refuses to bind a listener
    with password auth + TLS disabled (``validate_transport_security``). The test
    process has no TLS certs, so it sets the explicit local-dev opt-out — exactly
    as a developer's ``.env`` does — so tests that start the real JDBC listener
    run. The transport-security gate itself is exercised with its own settings in
    test_wave_c_tls_required.py.
    """
    from shared.config.settings import get_settings
    monkeypatch.setattr(
        get_settings(), "GATEWAY_ALLOW_INSECURE_TRANSPORT", True, raising=False,
    )
    yield


@pytest.fixture(autouse=True)
def _default_session_revalidation_passthrough(request, monkeypatch):
    """Default the JDBC per-query session revalidation to a live-session
    pass-through (G2 / grok F-001-01).

    The JDBC query paths now re-validate the session upstream before dispatch.
    Gateway tests that drive those paths with a synthetic ``_jwt_token`` and no
    live model-service are testing query behavior (routing, shaping, protocol),
    not revocation, so upstream revalidation would otherwise fail-closed and
    mask what they assert. Tests that specifically exercise revocation patch
    ``src.jdbc.server.validate_session_upstream`` themselves, which overrides
    this default; tests calling ``src.auth.base.validate_session_upstream``
    directly are unaffected (this only rebinds the name imported into
    ``src.jdbc.server``). Opt out with ``@pytest.mark.no_session_passthrough``.
    """
    if request.node.get_closest_marker("no_session_passthrough"):
        return

    async def _passthrough(token):
        return None

    from src.jdbc import server

    # Undo test overrides before restoring the real authority bindings.
    monkeypatch.setattr(server, "validate_session_upstream", _passthrough)

    # Some tests put gateway/src on sys.path and import a separate module.
    try:
        from jdbc import server as legacy_server
    except ModuleNotFoundError as exc:
        if exc.name != "jdbc":
            raise
    else:
        monkeypatch.setattr(legacy_server, "validate_session_upstream", _passthrough)


@pytest.fixture(autouse=True)
def _default_execute_named_set_fetch(request):
    """Default the Execute-time named-set fetch to "this model has no named sets".

    ``_handle_execute`` fetches the model's saved named sets so it can inline
    them into the MDX before axis extraction, and Bug-7254 made that fetch fail
    CLOSED. Gateway tests that drive Execute with a synthetic ``jwt_token`` and
    no live model-service are testing MDX translation, protocol shaping or
    re-query behaviour — not named-set inlining — so before this fixture the
    unstubbed fetch issued a REAL outbound HTTP request. That passes on a
    developer box that can resolve the model-service host and fails with
    ``httpx.ConnectError: [Errno -3] Temporary failure in name resolution`` on
    every CI runner, which is exactly how a coding-tier suite ended up
    requiring live services (forbidden by the test strategy).

    Tests that DO exercise inlining monkeypatch
    ``xmla_server.get_model_named_sets`` themselves; their patch is applied
    after this fixture and therefore wins. Opt out entirely with
    ``@pytest.mark.no_named_set_stub``.
    """
    if request.node.get_closest_marker("no_named_set_stub"):
        yield
        return

    try:
        from src.dax import xmla_server
    except Exception:
        yield
        return

    async def _no_named_sets(*_args, **_kwargs):
        return []

    # Through monkeypatch, so a test's own patch of the same name is undone
    # first and the original, not this stub, is restored afterwards.
    request.getfixturevalue("monkeypatch").setattr(xmla_server, "get_model_named_sets", _no_named_sets)
    yield


@pytest.fixture(autouse=True)
def _default_execute_hierarchy_fetch(request):
    """Default the XMLA hierarchy-metadata fetch to "this model has no
    hierarchies" (Bug-10225).

    ``_fetch_model_metadata`` reads measures, dimensions and hierarchies as one
    required unit and fails CLOSED (``XmlaMetadataUnavailableError`` -> 503)
    when any of them cannot be read, so Excel is never served from partial
    metadata. Before that rule, a failed hierarchy read was only logged, and
    tests that stub measures and dimensions but not hierarchies passed on
    partial metadata while their unstubbed call went out over the network.
    Under the fail-closed rule that call makes every such test a 503 on a
    runner that cannot resolve the model-service host.

    Tests that exercise hierarchies monkeypatch
    ``xmla_server.get_model_hierarchies`` themselves; their patch is applied
    after this fixture and wins. Opt out with ``@pytest.mark.no_hierarchy_stub``.
    """
    if request.node.get_closest_marker("no_hierarchy_stub"):
        yield
        return

    try:
        from src.dax import xmla_server
    except Exception:
        yield
        return

    async def _no_hierarchies(*_args, **_kwargs):
        return []

    request.getfixturevalue("monkeypatch").setattr(xmla_server, "get_model_hierarchies", _no_hierarchies)
    yield


@pytest.fixture(autouse=True)
def _default_discover_kpi_fetch(monkeypatch):
    """Default the XMLA KPI catalogue fetch to an empty list for unit tests."""
    from src.dax import xmla_server

    async def no_kpis(*_args, **_kwargs):
        return []

    monkeypatch.setattr(xmla_server, "get_model_kpis", no_kpis)


@pytest.fixture(autouse=True)
def _reset_xmla_member_cache():
    """Isolate the process-global XMLA member/metadata caches (Bug-6602).

    The resolved model slug cache and ``src.dax.member_cache`` hold metadata keyed by
    (tenant, model, persona, principal, ...). Many gateway tests reuse the same
    tenant/model ids with DIFFERENT monkeypatched metadata, so without a reset an
    entry cached by one test would be served to the next (stale, order-dependent
    failures). Clearing before AND after every test keeps each hermetic.
    """
    try:
        from src.dax import member_cache, xmla_server
    except Exception:
        yield
        return
    member_cache._reset_for_tests()
    xmla_server._SLUG_BY_MODEL_ID.clear()
    yield
    member_cache._reset_for_tests()
    xmla_server._SLUG_BY_MODEL_ID.clear()


@pytest.fixture(scope="module")
async def report_model(tenant_schema_pool, deploy_bytecode_cache):
    """Reuse DDL and the router interpreter, with fresh data and XMLA sessions."""
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import create_async_engine

    from shared.tests.named_set_boundary import named_set_model, router_queries
    from shared.tests.real_pg import registered_tenant_authority, require_real_pg_urls
    from shared.tests.schema_setup import empty_reused_schema

    url, = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    async with (
        tenant_schema_pool.schema(url) as schema,
        router_queries(schema, None, tenant_id="named-set-boundary") as execute,
    ):
        @asynccontextmanager
        async def model(**options):
            execute.calls.clear()
            try:
                with pytest.MonkeyPatch.context() as patch:
                    async with (
                        registered_tenant_authority(url, patch, tenant_id=execute.tenant_id),
                        named_set_model(schema=schema, **options) as config,
                    ):
                        yield config, execute
            finally:
                engine = create_async_engine(url)
                try:
                    async with engine.begin() as conn:
                        await empty_reused_schema(conn, schema)
                finally:
                    await engine.dispose()

        yield model


@pytest.fixture
def serve_live_xmla_model(monkeypatch):
    """The model service's listing and live identity for one deployed model.

    A test that resolves a deployed version also has an owner that confirms it.
    ``version`` may be a callable, for a model republished during the test.
    """
    from src.dax import xmla_server

    def serve(version, *, model_id="model-1", project_id="project-1", slug="m"):
        def current():
            return version() if callable(version) else version

        async def models(*_args, **_kwargs):
            return [{"id": model_id, "project_id": project_id, "project_slug": "project",
                     "slug": slug, "deployed_version_id": current()}]

        async def freshness(*_args, **_kwargs):
            return {"model_id": model_id, "model_slug": slug, "project_slug": "project",
                    "status": "active", "deployed_version_id": current(), "deploy_epoch": 1,
                    "persona_slug": None, "kpi_fingerprint": "unchanged"}

        monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
        monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)

    return serve
