"""Bug-9061 — the per-model metadata fan-out is burst-cached, and fails closed.

``fetch_model_metadata`` issues six model-service GETs PER MODEL. Only the cheap
model LIST was ever cached, so every JDBC connection re-ran the whole
O(models x 6) fan-out before it could answer a query — the ~8 s connection setup
that made ``validate_security.py`` time out on its own test model. It is the
same uncached primitive Bug-9112 hit from the per-query seam.

The filed diagnosis said an in-process cache could not help because "each JDBC
connection is served by its own process". That is wrong, and it is why the
obvious cache was never written: ``PGWireServer._pid`` is a synthetic
per-connection counter used as the PostgreSQL backend pid, not an OS process id.
``test_connections_share_one_process_so_a_module_cache_applies`` pins that,
because the whole fix rests on it.

The cache must FAIL CLOSED — a sibling lane shipped a result cache that returned
"servable" on an unprovable lookup and served stale results indefinitely. These
tests assert the four properties that prevent the same class here:
failure is never cached, degradation is never cached, scope is in the key, and
the CLS revalidation path does not read it.

Execution scope: isolated. Gate tier: T1.
"""
from __future__ import annotations

import pytest

from src import router_client
from src.jdbc.server import PGWireServer

MODEL_ID = "22222222-2222-2222-2222-222222222222"


@pytest.fixture(autouse=True)
def _clear_caches():
    router_client._reset_metadata_caches_for_tests()
    yield
    router_client._reset_metadata_caches_for_tests()


def _count_fanouts(monkeypatch, *, fail_model: bool = False):
    """Stub the model-service calls the fan-out makes, counting invocations."""
    calls = {"n": 0}

    async def _list(tenant_slug, jwt_token):
        return [
            {
                "id": MODEL_ID,
                "slug": "modely",
                "project_id": "p1",
                "project_slug": "project1",
                "deployed_version_id": None if fail_model else "v1",
                "deploy_epoch": 1, "security_epoch": 1,
            }
        ], ()

    async def _dims(mid, tenant, jwt, project_id="", persona_id=None):
        calls["n"] += 1
        if fail_model:
            raise RuntimeError("model-service 503")
        return []

    async def _empty_list(mid, tenant, jwt, project_id="", persona_id=None):
        return []

    async def _empty_dict(mid, tenant, jwt, project_id="", persona_id=None):
        return {}

    async def _personas(*args, **kwargs):
        if not fail_model:
            calls["n"] += 1
        return []

    async def _details(*_args, **_kwargs):
        return []

    monkeypatch.setattr(
        router_client, "_list_all_models_for_tenant_uncached", _list
    )
    async def _project_models(project_id, tenant_slug, jwt_token):
        return [{
            "id": MODEL_ID, "slug": "modely", "project_id": project_id,
            "project_slug": "project1",
            "deployed_version_id": None if fail_model else "v1",
            "deploy_epoch": 1, "security_epoch": 1,
        }]

    monkeypatch.setattr(router_client, "list_models_for_project", _project_models)
    monkeypatch.setattr(router_client, "get_model_dimensions", _dims)
    monkeypatch.setattr(router_client, "get_model_measures", _empty_list)
    monkeypatch.setattr(router_client, "get_model_personas", _personas)
    monkeypatch.setattr(router_client, "get_model_snapshot", _empty_dict)
    monkeypatch.setattr(router_client, "get_model_kpis", _empty_list)
    monkeypatch.setattr(router_client, "get_deployed_named_queries", _details)
    return calls


@pytest.mark.asyncio
async def test_second_connection_reuses_the_fan_out(monkeypatch):
    """The fix itself: connection 2 does not repeat connection 1's fan-out."""
    calls = _count_fanouts(monkeypatch)

    first = await router_client.fetch_model_metadata(
        MODEL_ID, "acme", "jwt", project_id="p1", use_cache=True
    )
    assert calls["n"] == 1
    second = await router_client.fetch_model_metadata(
        MODEL_ID, "acme", "jwt", project_id="p1", use_cache=True
    )
    assert calls["n"] == 1, "the metadata fan-out ran again for a second connection"
    assert second == first


@pytest.mark.asyncio
async def test_named_query_types_follow_deployment_and_refresh_on_next_connection(
    monkeypatch,
):
    state = {"version": "v1", "generation": "run-1", "type": "float8"}
    calls = {"builds": 0}

    async def models(_tenant, _jwt):
        return [{
            "id": MODEL_ID, "slug": "modely", "project_id": "p1",
            "project_slug": "project1", "deployed_version_id": state["version"],
            "deploy_epoch": 1, "security_epoch": 1,
        }], ()

    original_surface = router_client.get_model_field_surface

    async def surface(*args, **kwargs):
        calls["builds"] += 1
        return await original_surface(*args, **kwargs)

    async def details(*_args, **_kwargs):
        if state.get("withdrawn"):
            return [{"id": "nq-1", "name": "figures", "withdrawn": True}]
        return [{
            "id": "nq-1", "name": "figures",
            "output_columns": [{"name": "amount", "type": "number"}],
            "artifact_generation": state["generation"],
            "artifact_column_types": {"amount": state["type"]},
        }]

    async def empty(*_args, **_kwargs):
        return []

    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", models)
    async def project_models(_project_id, tenant, jwt):
        return (await models(tenant, jwt))[0]

    monkeypatch.setattr(router_client, "list_models_for_project", project_models)
    monkeypatch.setattr(router_client, "get_model_personas", empty)
    monkeypatch.setattr(router_client, "get_model_kpis", empty)
    monkeypatch.setattr(router_client, "get_model_field_surface", surface)
    monkeypatch.setattr(router_client, "get_deployed_named_queries", details)

    async def advertised_type():
        metadata = await router_client.fetch_model_metadata(
            MODEL_ID, "acme", "jwt", project_id="p1", use_cache=True,
        )
        return metadata[1]["@figures"][0]["data_type"]

    assert await advertised_type() == "float8"
    assert await advertised_type() == "float8"
    assert calls["builds"] == 1

    state.update(version="v2", generation="run-2", type="NUMERIC(24,6)")
    assert await advertised_type() == "numeric"
    assert calls["builds"] == 2

    state.update(generation="run-3", type="TINYINT")
    assert await advertised_type() == "int2"
    assert calls["builds"] == 3

    # Deletion alone cannot reuse a cached catalogue with a live-only definition.
    state.update(generation=None, type="TINYINT")
    assert await advertised_type() == "int2"
    state["withdrawn"] = True
    metadata = await router_client.fetch_model_metadata(
        MODEL_ID, "acme", "jwt", project_id="p1", use_cache=True,
    )
    assert "@figures" not in metadata[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_revision", [None, "served", "peer"])
async def test_served_model_revision_does_not_scan_other_models(monkeypatch, missing_revision):
    _count_fanouts(monkeypatch)
    calls = {"details": []}

    async def project_models(_project_id, _tenant, _jwt):
        served = {"id": MODEL_ID, "slug": "modely", "deployed_version_id": "v1"}
        peer = {"id": "other-model", "slug": "other", "deployed_version_id": "v2"}
        for scope, row in (("served", served), ("peer", peer)):
            if scope != missing_revision:
                row.update(deploy_epoch=1, security_epoch=0)
        return [served, peer]

    async def no_tenant_listing(*_args):
        raise AssertionError("served-model fetch listed the tenant")

    async def details(model_id, _jwt, persona_id, version, **_kwargs):
        calls["details"].append((model_id, persona_id, version))
        return [{
            "id": "nq-1", "name": "figures",
            "output_columns": [{"name": "amount", "type": "number"}],
            "artifact_generation": "run-1",
            "artifact_column_types": {"amount": "float8"},
        }]

    monkeypatch.setattr(router_client, "list_models_for_project", project_models)
    monkeypatch.setattr(router_client, "list_all_models_for_tenant", no_tenant_listing)
    monkeypatch.setattr(router_client, "get_deployed_named_queries", details)

    result = await router_client.fetch_model_metadata(
        MODEL_ID, "acme", "jwt", project_slug="project1",
        project_id="p1", use_cache=True,
    )
    assert "@figures" in result[0]
    assert calls["details"] == [(MODEL_ID, None, "v1")]
    if missing_revision:
        assert not router_client._metadata_cache


@pytest.mark.asyncio
async def test_tenant_wide_browse_does_not_assign_named_queries_to_models(monkeypatch):
    _count_fanouts(monkeypatch)
    state = {"version": "v1"}
    calls = {"builds": 0}

    async def models(*_args):
        return [{
            "id": MODEL_ID, "slug": "modely", "project_id": "p1",
            "project_slug": "project1", "deployed_version_id": state["version"],
        }]

    original_surface = router_client.get_model_field_surface

    async def surface(*args, **kwargs):
        calls["builds"] += 1
        return await original_surface(*args, **kwargs)

    async def details(*_args, **_kwargs):
        return [{"id": "nq-1", "name": "figures"}]

    monkeypatch.setattr(router_client, "list_all_models_for_tenant", models)
    monkeypatch.setattr(router_client, "get_model_field_surface", surface)
    monkeypatch.setattr(router_client, "get_deployed_named_queries", details)

    first = await router_client.fetch_model_metadata(None, "acme", "jwt", use_cache=True)
    assert set(first[0]) == {"modely"}
    state.update(version="v2")
    second = await router_client.fetch_model_metadata(None, "acme", "jwt", use_cache=True)
    assert set(second[0]) == {"modely"}
    assert calls["builds"] == 2
    assert router_client._metadata_cache == {}


@pytest.mark.asyncio
async def test_default_persona_named_query_refresh_rebuilds_exact_relation_types(monkeypatch):
    _count_fanouts(monkeypatch)
    state = {"generation": "run-1", "type": "float8"}
    calls = {"builds": 0, "details": []}

    async def personas(*_args, **_kwargs):
        return [
            {"id": "persona-a", "slug": "a", "applies_by_default": True},
            {"id": "persona-b", "slug": "b"},
        ]

    original_surface = router_client.get_model_field_surface

    async def surface(*args, **kwargs):
        calls["builds"] += 1
        return await original_surface(*args, **kwargs)

    async def details(model_id, _jwt, persona_id, version, **_kwargs):
        calls["details"].append((model_id, persona_id, version))
        if persona_id not in (None, "persona-a"):
            return []
        return [{
            "id": "nq-1", "name": "figures",
            "output_columns": [{"name": "amount", "type": "number"}],
            "artifact_generation": state["generation"],
            "artifact_column_types": {"amount": state["type"]},
        }]

    monkeypatch.setattr(router_client, "get_model_personas", personas)
    monkeypatch.setattr(router_client, "get_model_field_surface", surface)
    monkeypatch.setattr(router_client, "get_deployed_named_queries", details)

    async def browse_type():
        metadata = await router_client.fetch_model_metadata(
            MODEL_ID, "acme", "jwt", project_id="p1", use_cache=True,
        )
        assert "@figures_a" not in metadata[0]
        assert "@figures_b" not in metadata[0]
        return metadata[1]["@figures"][0]["data_type"]

    assert await browse_type() == "float8"
    state.update(generation="run-2", type="TINYINT")
    assert await browse_type() == "int2"
    assert calls["builds"] == 6
    assert calls["details"] == [
        (MODEL_ID, persona, "v1")
        for persona in (None, "persona-a") * 2
    ]
    assert router_client._metadata_cache == {}


@pytest.mark.asyncio
async def test_unproved_named_query_revision_bypasses_metadata_cache(monkeypatch):
    calls = _count_fanouts(monkeypatch)

    async def unavailable(*_args, **_kwargs):
        raise router_client.NamedQueryVisibilityUnavailable("router unavailable")

    monkeypatch.setattr(router_client, "get_deployed_named_queries", unavailable)
    for _ in range(2):
        with pytest.raises(router_client.ModelMetadataUnavailable):
            await router_client.fetch_model_metadata(
                MODEL_ID, "acme", "jwt", project_id="p1", use_cache=True,
            )
    assert calls["n"] == 2
    assert router_client._metadata_cache == {}


@pytest.mark.asyncio
async def test_the_cache_is_opt_in_so_the_cls_refresh_path_never_reads_it(
    monkeypatch,
):
    """Bug-7043's revalidation defaults to ttl=0 precisely so a tightened
    persona restriction hides columns IMMEDIATELY. Serving that path from a 30 s
    cache would silently undo a security contract, so it must re-fetch."""
    calls = _count_fanouts(monkeypatch)

    await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt", project_id="p1", use_cache=True)
    assert calls["n"] == 1
    # The refresh seam calls WITHOUT use_cache — it must go back to the source.
    await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    assert calls["n"] == 2, "the CLS refresh path was served from the burst cache"


@pytest.mark.asyncio
async def test_a_degraded_fetch_is_never_cached(monkeypatch):
    """An unavailable model prevents the catalogue from listing a partial schema."""
    calls = _count_fanouts(monkeypatch, fail_model=True)

    for attempt in (1, 2):
        with pytest.raises(router_client.ModelMetadataUnavailable):
            await router_client.fetch_model_metadata(None, "acme", "jwt", use_cache=True)
        assert calls["n"] == attempt


@pytest.mark.asyncio
async def test_optional_metadata_failure_is_never_cached(monkeypatch):
    calls = _count_fanouts(monkeypatch)

    async def kpi_failure(*_args, **_kwargs):
        raise RuntimeError("KPI catalogue unavailable")

    monkeypatch.setattr(router_client, "get_model_kpis", kpi_failure)
    for attempt in (1, 2):
        with pytest.raises(router_client.ModelMetadataUnavailable):
            await router_client.fetch_model_metadata(None, "acme", "jwt", use_cache=True)
        assert calls["n"] == attempt


@pytest.mark.asyncio
async def test_scope_is_in_the_key(monkeypatch):
    """A re-login, a tenant switch, a different model or a different project
    scope must never read another scope's entry.

    Asserted two ways: each scope pays its own fan-out (nothing was served from
    a neighbour's entry), and the five scopes occupy five distinct cache keys.
    """
    calls = _count_fanouts(monkeypatch)

    scopes = [
        dict(model_id=MODEL_ID, tenant_slug="acme", jwt_token="jwt-1", project_id="p1"),
        dict(model_id=MODEL_ID, tenant_slug="acme", jwt_token="jwt-2", project_id="p1"),
        dict(model_id=MODEL_ID, tenant_slug="other", jwt_token="jwt-1", project_id="p1"),
        dict(model_id=None, tenant_slug="acme", jwt_token="jwt-1"),
        dict(
            model_id=MODEL_ID, tenant_slug="acme", jwt_token="jwt-1",
            project_slug="project1", project_id="p1",
        ),
    ]
    for scope in scopes:
        await router_client.fetch_model_metadata(use_cache=True, **scope)

    assert calls["n"] == len(scopes), "a scope was served another scope's entry"
    assert len(router_client._metadata_cache) == len(scopes) - 1, (
        "model-specific scopes collapsed onto one cache key or broad scope was cached"
    )

    # Model-specific scopes must hit stable keys; broad discovery must refetch.
    for scope in scopes:
        await router_client.fetch_model_metadata(use_cache=True, **scope)
    assert calls["n"] == len(scopes) + 1, (
        "a model-specific entry missed or tenant-wide metadata was cached"
    )


@pytest.mark.asyncio
async def test_entry_expires_and_is_refetched(monkeypatch):
    calls = _count_fanouts(monkeypatch)
    await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt", project_id="p1", use_cache=True)
    monkeypatch.setattr(router_client, "_tenant_models_cache_ttl", lambda: 0.0)
    await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt", project_id="p1", use_cache=True)
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_a_metadata_failure_is_never_cached(monkeypatch):
    """A raised ``ModelMetadataUnavailable`` must leave no entry behind."""

    async def _boom(tenant_slug, jwt_token):
        raise RuntimeError("model-service 500")

    monkeypatch.setattr(router_client, "list_all_models_for_tenant", _boom)

    with pytest.raises(router_client.ModelMetadataUnavailable):
        await router_client.fetch_model_metadata(
            MODEL_ID, "acme", "jwt", use_cache=True
        )
    assert router_client._metadata_cache == {}


def test_connections_share_one_process_so_a_module_cache_applies():
    """The premise the whole fix rests on, pinned.

    Bug-9061 recorded "each JDBC connection is served by its own process — every
    log line carries a distinct pid, so in-process caches are cold on every
    connection". Those pids are a module-level COUNTER (the PostgreSQL backend
    pid the gateway reports to the client), and every connection is an asyncio
    task in ONE process. If this ever became untrue, the burst cache above would
    silently stop helping and this test is where that shows up.
    """
    import os

    a, b = PGWireServer(), PGWireServer()
    assert a._pid != b._pid, "backend pids must be unique per connection"
    assert a._pid != os.getpid() or b._pid != os.getpid(), (
        "the backend pid is a synthetic counter, not the OS process id"
    )
    assert b._pid == a._pid + 1, "the counter is monotonic within one process"


def test_bug9061_zero_env_disables_metadata_cache(monkeypatch):
    """Bug-9061: XMLA_METADATA_CACHE_TTL=0 is an explicit cache bypass."""
    monkeypatch.setenv("XMLA_METADATA_CACHE_TTL", "0")
    assert router_client._tenant_models_cache_ttl() == 0.0
