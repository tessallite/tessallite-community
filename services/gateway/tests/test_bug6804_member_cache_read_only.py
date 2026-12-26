"""Bug-6804: ``member_cache.get_member_data`` hands out the SHARED cached
object. Its consumers must treat it as read-only, or one request would corrupt
the member list for every other user until the entry expires.

This proves the Discover consumers (every MDSCHEMA rowset built from member
data, and the cache-only cardinality reader) leave a cached value unchanged.
Test escape: no test checked that a cached value survives a read. Guard: this
file. Tier: T1.
"""
from __future__ import annotations

import copy

from src.dax import member_cache, xmla_server
from src.dax.mdschema import _get_rows


def _cached_value():
    return {
        "members": [{"key_value": "DE", "caption": "Germany"},
                    {"key_value": "FR", "caption": "France"}],
        "members_by_level": {"0": [{"key_value": "EU", "caption": "Europe"}],
                             "1": [{"key_value": "DE", "parent": "EU"}]},
        "levels": ["region", "country"],
    }


def test_discover_rowsets_do_not_mutate_cached_member_data():
    dims = [{"name": "country"}, {"name": "Geo", "source": "hierarchy",
                                 "levels": [{"name": "region", "ordinal": 0},
                                            {"name": "country", "ordinal": 1}]}]
    member_data = {"country": _cached_value(), "Geo": _cached_value()}
    before = copy.deepcopy(member_data)
    for rtype in ("MDSCHEMA_MEMBERS", "MDSCHEMA_HIERARCHIES", "MDSCHEMA_LEVELS"):
        _get_rows(rtype, "m", "m1", [{"name": "Amount"}], dims, "", {}, {},
                  [], member_data, None, [], [], [])
    assert member_data == before


def test_cache_only_reader_returns_new_objects():
    member_cache._member_cache.clear()
    dim = {"name": "country"}
    value = _cached_value()
    key = xmla_server._discover_member_cache_key(
        model_id="m1", persona_id=None, freshness_key="current",
        principal_key=member_cache.principal_fingerprint("tok"),
        dimension=dim, member_filter=None, level_filter=None, tree_op=None,
        flat_fetch_limit=xmla_server._member_page_limit() + 1,
    )
    member_cache.put_member_data(key, value)
    before = copy.deepcopy(value)
    out = xmla_server._cached_browse_member_data(
        model_id="m1", persona_id=None, freshness_key="current", jwt_token="tok", dimensions=[dim],
    )
    out["[Dimensions].[country]"]["members"] = []
    assert member_cache.get_member_data(key) == before
    member_cache._member_cache.clear()
