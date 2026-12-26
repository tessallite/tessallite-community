"""Bug-6623(2): router_client.get_model_hierarchies completeness contract.

With ``include_details=True`` the enriched hierarchy list is authoritative ONLY
when the detailed read succeeded. A failed detailed read must PROPAGATE
(raise), not silently degrade to a shallow, level-less list; otherwise the
XMLA metadata cache (``_load_model_metadata_cached``, which caches only a
non-raising return) freezes a wrong-shape (flat) hierarchy set for
the whole cache TTL. These tests pin the producer side of that contract; the
consumer side (partial not cached, re-fetch next call) is pinned by
``test_bug_6602_member_discover_freeze.py::...partial_preserve_and_no_cache``.
"""
from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.router_client import get_model_hierarchies  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("GET", "http://model-service/x"),
                response=httpx.Response(self.status_code),
            )

    def json(self):
        return self._payload


class _FakeClient:
    """Returns the hierarchy list on ``.../hierarchies`` and every hierarchy
    with its detail payload (with a configurable status) on
    ``.../hierarchies/with-levels``."""

    def __init__(self, *, detail_status: int):
        self.detail_status = detail_status
        self.calls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def get(self, url, headers=None, params=None):
        self.calls.append(url)
        if url.endswith("/hierarchies"):
            return _FakeResponse(
                200,
                [{"id": "h1", "name": "Time"}, {"id": "h2", "name": "Geo"}],
            )
        assert url.endswith("/hierarchies/with-levels"), url
        return _FakeResponse(
            self.detail_status,
            [
                {"id": hid, "name": hid, "levels": [{"name": f"{hid}-lvl"}]}
                for hid in ("h1", "h2")
            ],
        )


def _patch_client(monkeypatch, *, detail_status: int) -> list[_FakeClient]:
    made: list[_FakeClient] = []

    def _factory(**_kwargs):
        client = _FakeClient(detail_status=detail_status)
        made.append(client)
        return client

    monkeypatch.setattr("src.router_client.httpx.AsyncClient", _factory)
    return made


@pytest.mark.asyncio
async def test_detail_failure_propagates_not_swallowed(monkeypatch):
    """A failing detailed read must raise, not return a shallow list, so the
    caller never caches an incomplete (flat) hierarchy set."""
    _patch_client(monkeypatch, detail_status=500)
    with pytest.raises(httpx.HTTPStatusError):
        await get_model_hierarchies(
            "m1", "acme", "tok", project_id="p1", include_details=True,
        )


@pytest.mark.asyncio
async def test_all_details_ok_returns_enriched_list(monkeypatch):
    """Every hierarchy arrives with its detail levels, from one read.

    Bug-17555: each model-service catalogue read binds the caller's surface
    through the query router, so a read per hierarchy made a cold Excel
    catalogue load wait on one router round trip per hierarchy."""
    made = _patch_client(monkeypatch, detail_status=200)
    result = await get_model_hierarchies(
        "m1", "acme", "tok", project_id="p1", include_details=True,
    )
    assert [h["id"] for h in result] == ["h1", "h2"]
    assert all(h.get("levels") for h in result), (
        "each hierarchy must carry its detail levels on the happy path"
    )
    assert [call.rsplit("/", 1)[-1] for call in made[0].calls] == ["with-levels"]


@pytest.mark.asyncio
async def test_include_details_false_skips_detail_fetch(monkeypatch):
    """With include_details=False no detailed read is made, so a detail-read
    outage cannot affect the shallow list."""
    made = _patch_client(monkeypatch, detail_status=500)
    result = await get_model_hierarchies(
        "m1", "acme", "tok", project_id="p1", include_details=False,
    )
    assert [h["id"] for h in result] == ["h1", "h2"]
    # Only the base list URL was hit; no detail URLs.
    assert len(made[0].calls) == 1
    assert made[0].calls[0].endswith("/hierarchies")


# The stale-row cases (a hierarchy listed, then deleted before its own detail
# read answered 404/410) are gone with the per-hierarchy reads: the list and the
# details now come from one response, so no row can go stale between them.
