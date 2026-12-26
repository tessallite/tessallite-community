"""Bug-5738: the XMLA credential cache is bounded.

Before the fix ``put`` had no entry cap and never swept expired entries, so an
entry stayed in memory until the same credentials were read again.
"""
from __future__ import annotations

import pytest

from src.dax import credential_cache as cc


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    cc._reset_for_tests()
    monkeypatch.setattr(cc, "_MAX_ENTRIES", 3, raising=False)
    monkeypatch.setattr(cc, "default_ttl", lambda: 600)
    yield
    cc._reset_for_tests()


def test_put_at_cap_sweeps_expired_entries(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(cc.time, "monotonic", lambda: clock[0])
    cc.put("old1", "pw", "t1")
    cc.put("old2", "pw", "t2")
    clock[0] += 601  # both expire
    cc.put("live", "pw", "t3")
    cc.put("new", "pw", "t4")  # at cap: sweep removes the two expired entries

    assert len(cc._cache) == 2
    assert len(cc._user_index) == 2
    assert cc.get("live", "pw") == "t3"
    assert cc.get("new", "pw") == "t4"


def test_put_at_cap_evicts_oldest_live_entry(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(cc.time, "monotonic", lambda: clock[0])
    for i in range(3):
        cc.put(f"u{i}", "pw", f"t{i}")
        clock[0] += 1
    cc.put("u3", "pw", "t3")

    assert len(cc._cache) == 3
    assert cc.get("u0", "pw") is None  # oldest evicted
    assert [cc.get(f"u{i}", "pw") for i in (1, 2, 3)] == ["t1", "t2", "t3"]
    assert len(cc._user_index) == 3


def test_refreshing_an_existing_entry_at_cap_evicts_nothing(monkeypatch):
    for i in range(3):
        cc.put(f"u{i}", "pw", f"t{i}")
    cc.put("u1", "pw", "t1b")
    assert [cc.get(f"u{i}", "pw") for i in range(3)] == ["t0", "t1b", "t2"]


def test_personal_access_token_requires_a_fresh_exchange():
    password = "tesspat_a1b2c3d4e5f6_example"
    cc.put("user@example.test", password, "issued-jwt", scope="acme")

    assert cc.get("user@example.test", password, scope="acme") is None
