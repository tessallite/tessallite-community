"""Bug-9784: MDSCHEMA_HIERARCHIES / MDSCHEMA_LEVELS told Excel every field had
6 members and every level 0, because member data was loaded only for
MDSCHEMA_MEMBERS. They now read member counts already held in the member cache
from a browse (never fetching), through the SAME cache key the loader writes.

Test escape: cardinality columns were never asserted against member data.
Guard: this file. Tier: T1 (metadata estimates).
"""
from __future__ import annotations

import pytest

from src.dax import member_cache, xmla_server
from src.dax.mdschema import _rows_hierarchies, _rows_levels


@pytest.fixture(autouse=True)
def _clean_cache():
    member_cache._member_cache.clear()
    yield
    member_cache._member_cache.clear()


def _seed(dim, members):
    key = xmla_server._discover_member_cache_key(
        model_id="m1", persona_id=None, freshness_key="current",
        principal_key=member_cache.principal_fingerprint("tok"),
        dimension=dim, member_filter=None, level_filter=None, tree_op=None,
        flat_fetch_limit=xmla_server._member_page_limit() + 1,
    )
    member_cache.put_member_data(key, {"members": members, "levels": ["ignored"]})


def test_cached_browse_counts_reach_hierarchy_and_level_cardinality():
    dim = {"name": "country"}
    _seed(dim, [{"key_value": c} for c in ("DE", "FR", "IT")])
    data = xmla_server._cached_browse_member_data(
        model_id="m1", persona_id=None, freshness_key="current", jwt_token="tok", dimensions=[dim],
    )
    assert data == {"[Dimensions].[country]": {"members": [{"key_value": c} for c in ("DE", "FR", "IT")]}}
    hier_rows = _rows_hierarchies("m1", [dim], [], data)
    assert [r["HIERARCHY_CARDINALITY"] for r in hier_rows if r["HIERARCHY_NAME"] == "country"] == ["3"]
    level_rows = _rows_levels("m1", [dim], data)
    assert [r["LEVEL_CARDINALITY"] for r in level_rows if r["LEVEL_NUMBER"] == "1"] == ["3"]


def test_no_cached_browse_means_no_member_data_and_no_fetch():
    data = xmla_server._cached_browse_member_data(
        model_id="m1", persona_id=None, freshness_key="current", jwt_token="tok",
        dimensions=[{"name": "country"}],
    )
    assert data == {}
