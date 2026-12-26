"""C6DR-F1: an unreadable Named Query verdict must not be cached as a good one.

Bug-9186 (rule-4 wave 2) made the JDBC catalogue advertise a Named Query only
when the query-router says its definition BINDS for that persona. The verdict is
fetched inside ``fetch_model_metadata``, and its fail-closed branch returned an
empty set on any error -- indistinguishable from the honest verdict "this
persona narrows away every Named Query".

``fetch_model_metadata`` caches a completed build for the metadata TTL, gated on
``_degraded_models == 0`` (the Bug-9061 rule: "only a COMPLETE fetch is cached
... never pinned for the TTL -- that is how a transient model-service blip would
turn into 30 s of 'my model vanished'"). Because the verdict's failure was
invisible, a build during a brief query-router outage produced an ``@NQ``-less
catalogue that the gate then stored as good: every Named Query relation vanished
from the catalogue for the whole TTL, for every caller sharing the principal
fingerprint, while the executor would still have accepted those queries.

The distinction this file pins is the whole fix: an EMPTY verdict is a real
answer and stays cacheable; an UNOBTAINABLE verdict raises and marks the build
degraded so it is not stored.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).parent.parent))

from src import router_client  # noqa: E402


def _patch_model(monkeypatch):
    """A deployed model carrying exactly one Named Query."""

    async def _models(*_a, **_kw):
        # A DEPLOYED model: the Named Query leg only runs for one, because the
        # relations are built from the deployed version snapshot.
        return [{
            "id": "m1", "project_id": "p1", "project_slug": "alpha",
            "slug": "sales", "description": "Sales",
            "deployed_version_id": "v1",
            "deploy_epoch": 1, "security_epoch": 1,
        }]

    async def _project_models(*_args):
        return await _models()

    monkeypatch.setattr(router_client, "list_all_models_for_tenant", _models)
    monkeypatch.setattr(router_client, "list_models_for_project", _project_models)
    monkeypatch.setattr(router_client, "get_model_personas", AsyncMock(return_value=[]))
    monkeypatch.setattr(router_client, "get_model_kpis", AsyncMock(return_value=[]))


def _relation_names(catalogue) -> list[str]:
    first = catalogue[0] if catalogue else {}
    if isinstance(first, dict):
        return [str(k) for k in first]
    return [str(x) for x in (first or [])]


@pytest.mark.asyncio
async def test_an_unobtainable_verdict_is_not_cached_as_a_good_catalogue(monkeypatch):
    """The defect, end to end: a fault during the build must not pin an
    ``@NQ``-less catalogue for the TTL. Pre-fix, phase 2 still served the
    cached empty catalogue (the review's probe recorded ``phase2 []``)."""
    _patch_model(monkeypatch)
    router_client.invalidate_metadata_cache() if hasattr(
        router_client, "invalidate_metadata_cache") else None

    async def _unobtainable(*_a, **_kw):
        raise router_client.NamedQueryVisibilityUnavailable("router unreachable")

    monkeypatch.setattr(
        router_client, "get_deployed_named_queries", _unobtainable,
    )
    with pytest.raises(router_client.ModelMetadataUnavailable):
        await router_client.fetch_model_metadata(
            "m1", "acme", "jwt-c6dr-f1", use_cache=True, project_id="p1",
        )

    async def _obtainable(*_a, **_kw):
        return [{"id": "nq-1", "name": "nq_ok"}]

    monkeypatch.setattr(
        router_client, "get_deployed_named_queries", _obtainable,
    )
    after_fault = await router_client.fetch_model_metadata(
        "m1", "acme", "jwt-c6dr-f1", use_cache=True, project_id="p1",
    )
    # ...and the SAME identity recovers immediately, because the degraded build
    # was never stored. This is the assertion that fails on the pre-fix code.
    assert any(n.startswith("@") for n in _relation_names(after_fault)), (
        "the catalogue built during the fault was cached, so the Named Query "
        "stayed invisible after the fault cleared (C6DR-F1)"
    )


@pytest.mark.asyncio
async def test_a_genuinely_empty_verdict_remains_cacheable(monkeypatch):
    """The control, and the reason a blanket 'never cache an empty NQ set' fix
    would be wrong: a persona that narrows away every Named Query is a correct,
    complete answer and must not bust the cache."""
    _patch_model(monkeypatch)

    calls: list[int] = []

    async def _empty_but_answered(*_a, **_kw):
        calls.append(1)
        return []

    monkeypatch.setattr(
        router_client, "get_deployed_named_queries", _empty_but_answered,
    )
    first = await router_client.fetch_model_metadata(
        "m1", "acme", "jwt-c6dr-f1-empty", use_cache=True, project_id="p1",
    )
    second = await router_client.fetch_model_metadata(
        "m1", "acme", "jwt-c6dr-f1-empty", use_cache=True, project_id="p1",
    )

    assert not any(n.startswith("@") for n in _relation_names(first))
    assert not any(n.startswith("@") for n in _relation_names(second))
    # Served from the cache: the verdict was obtained, so the build was complete.
    assert len(calls) == 2  # Check the current revision on each connection.
    router_client.get_model_personas.assert_awaited_once()
