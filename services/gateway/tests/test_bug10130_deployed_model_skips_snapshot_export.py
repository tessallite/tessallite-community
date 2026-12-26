"""Bug-10130 — a deployed model's catalogue load never downloads the export bundle.

``fetch_model_metadata`` gathered ``get_model_snapshot`` (the full
``snapshot-export`` bundle, observed at 127 MB) for EVERY model, then replaced
it with the deployed version snapshot whenever the model was deployed. The
unused download timed out under load, the timeout marked the catalogue
incomplete, so it was never cached and every JDBC connection paid it again
(32 s connect). The warning logged ``str(exc)``, empty for a timeout.

Guards:
  * a deployed model's fan-out makes no snapshot-export call, and a second
    connection is served from the burst cache;
  * a model with no deployed version still fetches the live snapshot;
  * a failed optional fetch logs the exception type, so a timeout is diagnosable.

Execution scope: isolated. Gate tier: T2.
"""
from __future__ import annotations

import logging

import httpx
import pytest

from src import router_client

MODEL_ID = "44444444-4444-4444-4444-444444444444"
DEPLOYED_VERSION_ID = "55555555-5555-5555-5555-555555555555"


@pytest.fixture(autouse=True)
def _clear_caches():
    router_client._reset_metadata_caches_for_tests()
    yield
    router_client._reset_metadata_caches_for_tests()


def _stub(monkeypatch, *, deployed_version_id, snapshot_export):
    calls = {"snapshot_export": 0, "version_snapshot": 0, "dims": 0, "catalogue": 0}

    async def _list(tenant_slug, jwt_token):
        return [
            {
                "id": MODEL_ID,
                "slug": "modely",
                "project_id": "p1",
                "project_slug": "project1",
                "deployed_version_id": deployed_version_id,
                "deploy_epoch": 1, "security_epoch": 1,
            }
        ], ()

    async def _dims(mid, tenant, jwt, project_id="", persona_id=None):
        calls["dims"] += 1
        return []

    async def _empty_list(mid, tenant, jwt, project_id="", **kwargs):
        return []

    async def _snapshot_export(mid, tenant, jwt, project_id=""):
        calls["snapshot_export"] += 1
        return await snapshot_export()

    async def _version_snapshot(mid, version_id, tenant, jwt, project_id=""):
        calls["version_snapshot"] += 1
        return {"dimensions": [], "measures": [], "tables": [], "columns": []}

    async def _named_objects(*args, **_kwargs):
        return []

    async def _project_models(*args):
        return (await _list("", ""))[0]

    original_surface = router_client.get_model_field_surface

    async def _surface(*args, **kwargs):
        calls["catalogue"] += 1
        return await original_surface(*args, **kwargs)

    monkeypatch.setattr(router_client, "get_deployed_named_queries", _named_objects)
    monkeypatch.setattr(router_client, "get_model_field_surface", _surface)
    monkeypatch.setattr(router_client, "list_models_for_project", _project_models)
    monkeypatch.setattr(router_client, "_list_all_models_for_tenant_uncached", _list)
    monkeypatch.setattr(router_client, "get_model_dimensions", _dims)
    monkeypatch.setattr(router_client, "get_model_measures", _empty_list)
    monkeypatch.setattr(router_client, "get_model_personas", _empty_list)
    monkeypatch.setattr(router_client, "get_model_kpis", _empty_list)
    monkeypatch.setattr(router_client, "get_model_snapshot", _snapshot_export)
    monkeypatch.setattr(router_client, "get_model_version_snapshot", _version_snapshot)
    return calls


async def _timeout():
    # httpx timeouts stringify to "" — the exact case that logged a blank reason.
    raise httpx.ReadTimeout("")


async def _empty_snapshot():
    return {}


@pytest.mark.asyncio
async def test_deployed_model_makes_no_snapshot_export_call_and_is_cached(monkeypatch):
    calls = _stub(
        monkeypatch,
        deployed_version_id=DEPLOYED_VERSION_ID,
        snapshot_export=_timeout,
    )

    await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt", use_cache=True, project_id="p1")
    assert calls["snapshot_export"] == 0, (
        "a deployed model downloaded the snapshot-export bundle it never uses"
    )
    assert calls["version_snapshot"] == 0

    # With no failing optional fetch the catalogue is complete, so a second
    # connection is served from the burst cache instead of repeating the fan-out.
    await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt", use_cache=True, project_id="p1")
    assert calls["catalogue"] == 1, "a deployed model's catalogue was not cached"
    # Bug-10548: its live measure/dimension lists are never fetched at all.
    assert calls["dims"] == 0


@pytest.mark.asyncio
async def test_undeployed_model_still_fetches_the_live_snapshot(monkeypatch):
    calls = _stub(
        monkeypatch,
        deployed_version_id=None,
        snapshot_export=_empty_snapshot,
    )

    await router_client.fetch_model_metadata(MODEL_ID, "acme", "jwt")
    assert calls["snapshot_export"] == 1
    assert calls["version_snapshot"] == 0


@pytest.mark.asyncio
async def test_optional_fetch_timeout_logs_its_type(monkeypatch, caplog):
    _stub(monkeypatch, deployed_version_id=None, snapshot_export=_timeout)

    with caplog.at_level(logging.WARNING, logger=router_client.logger.name):
        with pytest.raises(router_client.ModelMetadataUnavailable):
            await router_client.fetch_model_metadata(None, "acme", "jwt")

    messages = [
        r.getMessage() for r in caplog.records
        if "Failed to fetch snapshot metadata" in r.getMessage()
    ]
    assert messages, "the snapshot failure was not logged"
    assert "ReadTimeout" in messages[0], (
        f"the timeout was logged without a diagnosable reason: {messages[0]!r}"
    )
