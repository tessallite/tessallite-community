from collections.abc import MutableMapping
from types import SimpleNamespace

import pytest

from shared.cache import result_cache
from shared.cache.result_cache import ResultCache


@pytest.mark.asyncio
@pytest.mark.parametrize("where, expected", [
    ("random() > 0", None),
    ("random_normal(0, 1) > 0", None),
    ("power(random(), 2) > 0", None),
    ("order_date > 'today'", None),
    ("order_date = 'today 00:00:00'", None),
    ("age(order_date) > INTERVAL '1 day'", None),
    ("CAST(region AS DATE) = order_date", None),
    ("DATE(region) = order_date", None),
    ("CAST(region AS pg_catalog.date) = order_date", None),
    ("CAST(region AS DATE[]) = ARRAY[order_date]", None),
    ("CAST('no' || 'w' AS TIMESTAMP) > order_date", None),
    ("CAST(TIME '12:00:00' AS pg_catalog.timetz) IS NOT NULL", None),
    ("CAST('12:00:00' AS TIME WITH TIME ZONE) IS NOT NULL", None),
    ("timezone('America/New_York', TIMETZ '12:00:00-05') IS NOT NULL", None),
    ("COALESCE(TIMETZ '12:00:00-05', NULL) = COALESCE(TIME '12:00:00', NULL)", None),
    ("COALESCE(order_time_with_zone, NULL) = COALESCE(order_time, NULL)", None),
    ("order_time_with_zone = 'T12:00:00'", None),
    ("order_time_with_zone = '12:00:00-05'", None),
    pytest.param(
        "(TIMETZ '12:00:00-05' AT TIME ZONE INTERVAL '-05:00') = ',12:00:00'", None,
        id="computed_timetz_delimited_input",
    ),
    pytest.param(
        "(TIMETZ '12:00:00-05' AT TIME ZONE INTERVAL '-05:00') = '12:00:00-05'", None,
        id="computed_timetz_fixed_offset",
    ),
    ("LOWER(region) = 'north'", None),
    ("NVL(region, 'north') = 'north'", None),
    ("EXISTS (SELECT 1 FROM (VALUES (TIMETZ '12:00:00-05')) v(local_time) "
     "WHERE v.local_time = 'T12:00:00')", None),
    ("EXISTS (SELECT 1 FROM (VALUES (TIMETZ '12:00:00-05')) v(local_time) "
     "WHERE v.local_time = 'T12:00:00 -05')", None),
    ("EXISTS (SELECT 1 FROM (VALUES (TIMETZ '12:00:00-05')) v(local_time) "
     "WHERE COALESCE(v.local_time, NULL) = '12:00:00,')", None),
    ("EXISTS (SELECT 1 FROM (VALUES (TIMETZ '12:00:00-05')) v(local_time) "
     "WHERE COALESCE(v.local_time, NULL) = '12:00:00-05')", None),
    ("EXISTS (SELECT 1 FROM (VALUES ('noon'::text)) v(label) "
     "WHERE COALESCE(v.label, NULL) = 'noon')", None),
    ("COALESCE(TIME '12:00:00', NULL) = COALESCE(TIME '12:00:00', NULL)", None),
    ("CAST('12:00:00-05' AS TIMETZ) IS NOT NULL", None),
    ("CAST(CAST('2025-03-08 12:00:00-05' AS TIMESTAMPTZ) AS TIMETZ) IS NOT NULL", None),
    ("age(DATE '2026-01-01', order_date) > INTERVAL '1 day'", None),
])
async def test_only_repeatable_queries_can_implicitly_match_materialized_results(monkeypatch, where, expected):
    import uuid
    from unittest.mock import AsyncMock
    from src.routing import named_query_resolver as resolver

    identity = uuid.uuid4()
    statement = f"SELECT order_date FROM math_model WHERE {where}"
    definition = resolver.NamedQueryDefinition(str(identity), "orders", statement)
    monkeypatch.setattr(resolver, "load_named_queries", AsyncMock(return_value={"@orders": definition}))
    monkeypatch.setattr(resolver, "_materialised_named_query_ids", AsyncMock(return_value={identity}))
    assert await resolver.matching_named_query("math-model", None, statement) == expected


@pytest.mark.asyncio
async def test_implicit_match_requires_repeatability_of_the_stored_definition(monkeypatch):
    import uuid
    from unittest.mock import AsyncMock
    from src.routing import named_query_resolver as resolver

    statement = "SELECT COALESCE('south', 'north') AS region FROM orders"
    definitions = {}
    for name, sql in (("alias", statement.replace("COALESCE", "NVL")), ("standard", statement)):
        definitions[f"@{name}"] = resolver.NamedQueryDefinition(str(uuid.uuid4()), name, sql)
    monkeypatch.setattr(resolver, "load_named_queries", AsyncMock(return_value=definitions))
    monkeypatch.setattr(
        resolver, "_materialised_named_query_ids",
        AsyncMock(side_effect=lambda _db, candidates: set(candidates)),
    )
    assert await resolver.matching_named_query("math-model", None, statement) == "@standard"


@pytest.mark.asyncio
@pytest.mark.parametrize("expression", ["@ -5", "@ (SUM(\"Sales\"))", "@ SUM(\"Sales\")"])
async def test_absolute_operator_survives_real_parameter_binding(monkeypatch, expression):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.api import routes

    shape = SimpleNamespace(model_parameter_names=(), model_parameters=())
    monkeypatch.setattr('src.api.query_parameters._resolve_parameter_authority', AsyncMock(return_value=(routes.SnapshotAuthority.DEPLOYED, shape)))
    monkeypatch.setattr('src.params.named_list_resolver.load_named_lists', AsyncMock(return_value={}))
    body = routes.ExecuteRequest(model_id="math-model", raw_query=f"SELECT {expression} AS result FROM math_model")
    await routes._bind_query_parameters(body, AsyncMock(), None)
    assert routes._parse(body) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("expression,cacheable,force_route", [
    ("RANDOM()", False, None),
    ("RANDOM_NORMAL(0, 1)", False, None),
    ("POWER(RANDOM(), 2)", False, None),
    ("PI()", False, None),
    ("SQRT(25)", False, None),
    ("NVL(CAST(2025 AS BIGINT), 1)", False, None),
    (None, True, None),
    *[(clock, False, route) for route in (None, "source") for clock in (
        "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP", "LOCALTIME",
        "LOCALTIMESTAMP", "now()", "transaction_timestamp()",
        "clock_timestamp()", "statement_timestamp()", "timeofday()",
        "DATE 'today'", "'now'::timestamp", "DATE 'tomorrow'", "DATE 'yesterday'",
        "E'tod\\141y'::date",
    )],
    ("TIMETZ '12:00:00-05' = '12:00:00'", False, None),
    ("TIMETZ '12:00:00-05' = TIME '12:00:00'", False, None),
    ("TIME '12:00:00' = COALESCE(TIMETZ '12:00:00-05', NULL)", False, None),
    ("COALESCE(TIME '12:00:00', TIMETZ '12:00:00-05')", False, None),
    ("TIME '12:00:00' = TIME '12:00:00'", False, None),
    ("TIMETZ '12:00:00-05' AT TIME ZONE 'America/New_York'", False, None),
    ("TIMETZ '12:00:00-05' AT TIME ZONE INTERVAL '-04:00'", False, None),
    ("TIMESTAMP '2026-05-15 12:00:00' AT TIME ZONE 'America/New_York'", False, None),
    ("DATE '2026-05-15'", False, "source"),
    ("'today'", True, "source"),
    ("'12:00:00'", True, "source"),
])
async def test_execute_cache_policy_preserves_request_freshness(monkeypatch, expression, cacheable, force_route):
    """Bugs12952/13017: live clocks bypass cache and implicit snapshot reuse."""
    await _check_execute_cache_policy(monkeypatch, expression, cacheable, force_route)


async def test_invalidated_named_query_reads_live_without_a_cache_lookup(monkeypatch):
    from shared.source_updates import SOURCE_UPDATE_REASON

    await _check_execute_cache_policy(
        monkeypatch, None, False, "source", fallback_reason=SOURCE_UPDATE_REASON,
    )


async def _check_execute_cache_policy(monkeypatch, expression, cacheable, force_route, *, fallback_reason=None):
    import src.api.composed_query as qr_composed_query
    import src.api.named_query_execution as qr_named_query_execution
    import src.api.query_parameters as qr_query_parameters
    import src.semantic.snapshot_resolver as qr_snapshot_resolver

    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from src.api import routes
    from src.ir.logical_query import BoundQuery

    class RoutedAfterCache(Exception):
        pass

    body = routes.ExecuteRequest(
        model_id="math-model",
        raw_query=f"SELECT {expression} AS result FROM math_model" if expression else "SELECT value AS result FROM math_model",
        protocol="jdbc" if expression else "mcp",
        force_route=force_route,
    )

    async def prepare(logical, *args, **kwargs):
        bound = BoundQuery(
            logical_query=logical,
            model=SimpleNamespace(id="math-model", slug="math_model", deployed_version_id="v1", deploy_epoch=1),
            resolved_measures=[], resolved_dimensions=[], resolved_filters=[],
        )
        return routes.GovernedQueryPreparation(
            logical_query=logical, bound=bound, persona=None,
            field_compatibility=None, compiled_rls=None, rls_policy_hash="",
        )

    lookup = MagicMock(return_value=None)
    if expression and not cacheable:
        import uuid
        from src.routing import named_query_resolver as resolver

        identity = uuid.uuid4()
        definition = resolver.NamedQueryDefinition(str(identity), "draws", body.raw_query)
        monkeypatch.setattr(resolver, "load_named_queries", AsyncMock(return_value={"@draws": definition}))
        monkeypatch.setattr(resolver, "_materialised_named_query_ids", AsyncMock(return_value={identity}))
        monkeypatch.setattr(qr_snapshot_resolver, "ensure_deployed_query_execution_supported", AsyncMock())
        saved_result = AsyncMock(return_value={"rows": [{"result": "stored-draw"}]})
        monkeypatch.setattr(qr_named_query_execution, "_handle_named_query_reference", saved_result)
    monkeypatch.setattr(qr_query_parameters, "_bind_query_parameters", AsyncMock())
    monkeypatch.setattr(qr_snapshot_resolver, "scalar_total_has_composite", AsyncMock(return_value=False))
    monkeypatch.setattr(qr_composed_query, "_prepare_composed_request", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr('src.api.governed_query._prepare_governed_query', prepare)
    monkeypatch.setattr(routes._cache, "get", lookup)
    monkeypatch.setattr('src.api.governed_query._route_prepared_query', AsyncMock(side_effect=RoutedAfterCache))
    with pytest.raises(RoutedAfterCache):
        await routes._handle_execute(
            body, AsyncMock(), "math-user", tenant_id="math-tenant", named_query_fallback_reason=fallback_reason,
        )
    assert lookup.call_count == int(cacheable)
    if expression and not cacheable:
        saved_result.assert_not_awaited()


# ---------------------------------------------------------------------------
# Core get/set/evict
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_miss_then_hit():
    cache = ResultCache(ttl_seconds=60)
    key = ("model1", "tenant1", "princHash", "queryHash")
    assert cache.get(key) is None

    data = {"columns": ["a"], "rows": [[1]]}
    cache.set(key, data)
    assert cache.get(key) is data


@pytest.mark.asyncio
async def test_ttl_zero_means_caching_disabled():
    """TTL=0 means caching is disabled — set is a no-op."""
    cache = ResultCache(ttl_seconds=0)
    key = ("m", "t", "p", "q")
    cache.set(key, {"rows": []})
    assert cache.get(key) is None


@pytest.mark.asyncio
async def test_evict_by_model_id():
    cache = ResultCache(ttl_seconds=60)
    k1 = ("model1", "t", "p", "q1")
    k2 = ("model1", "t", "p", "q2")
    k3 = ("model2", "t", "p", "q3")
    cache.set(k1, {"rows": []})
    cache.set(k2, {"rows": []})
    cache.set(k3, {"rows": []})
    cache.evict_model("model1")
    assert cache.get(k1) is None
    assert cache.get(k2) is None
    assert cache.get(k3) is not None


# ---------------------------------------------------------------------------
# clear()
# ---------------------------------------------------------------------------

def test_clear_removes_all_entries():
    cache = ResultCache(ttl_seconds=60)
    for i in range(5):
        cache.set((f"model{i}", "t", "p", "q"), {"rows": []})
    assert len(cache) == 5
    cache.clear()
    assert len(cache) == 0


def test_len_tracks_stored_entries():
    cache = ResultCache(ttl_seconds=60)
    assert len(cache) == 0
    cache.set(("m", "t", "p", "q"), {"rows": []})
    assert len(cache) == 1
    cache.set(("m2", "t", "p", "q"), {"rows": []})
    assert len(cache) == 2


# ---------------------------------------------------------------------------
# Hash helpers
# ---------------------------------------------------------------------------

def test_make_query_hash_is_deterministic():
    d = {"model_id": "abc", "measures": ["revenue"], "dims": ["region"]}
    h1 = ResultCache.make_query_hash(d)
    h2 = ResultCache.make_query_hash(d)
    assert h1 == h2


def test_make_query_hash_different_for_different_queries():
    h1 = ResultCache.make_query_hash({"measures": ["a"]})
    h2 = ResultCache.make_query_hash({"measures": ["b"]})
    assert h1 != h2


def test_make_principal_hash_is_deterministic():
    d = {"user_id": "u1", "groups": ["admin"]}
    h1 = ResultCache.make_principal_hash(d)
    h2 = ResultCache.make_principal_hash(d)
    assert h1 == h2


def test_make_principal_hash_different_for_different_principals():
    h1 = ResultCache.make_principal_hash({"user_id": "u1"})
    h2 = ResultCache.make_principal_hash({"user_id": "u2"})
    assert h1 != h2


def test_make_principal_hash_separates_same_identity_different_subject():
    """F-007-10: roles/groups/claims drive RLS rule matching — the same
    identity with a different matching subject must never share a cache
    entry (mirrors the dict shape built in routes._handle_execute)."""
    base = {
        "user_identity": "alice@x",
        "roles": ["viewer"],
        "groups": [],
        "claims": {},
    }
    h_base = ResultCache.make_principal_hash(base)
    h_roles = ResultCache.make_principal_hash({**base, "roles": ["admin"]})
    h_groups = ResultCache.make_principal_hash({**base, "groups": ["g1"]})
    h_claims = ResultCache.make_principal_hash(
        {**base, "claims": {"department": "sales-emea"}}
    )
    assert len({h_base, h_roles, h_groups, h_claims}) == 4


def test_make_query_hash_key_order_independent():
    """sort_keys=True in JSON serialisation ensures key order doesn't matter."""
    d1 = {"a": 1, "b": 2}
    d2 = {"b": 2, "a": 1}
    assert ResultCache.make_query_hash(d1) == ResultCache.make_query_hash(d2)


# ---------------------------------------------------------------------------
# evict_model with no matching keys is safe
# ---------------------------------------------------------------------------

def test_evict_nonexistent_model_is_safe():
    cache = ResultCache(ttl_seconds=60)
    cache.evict_model("nonexistent-model")  # must not raise
    assert len(cache) == 0


# ---------------------------------------------------------------------------
# Bug-8507 — bounded retention: expired sweep + hard max-entry bound
# ---------------------------------------------------------------------------


def test_result_cache_enforces_a_hard_size_bound():
    """Bug-8507: unbounded dict grew the process heap without limit.  Inserting
    more entries than max_entries must trigger eviction so the store stays
    bounded."""
    limit = 5
    cache = ResultCache(ttl_seconds=60, max_entries=limit)
    for i in range(limit + 20):
        cache.set((f"model-{i}", "t", "p", f"q-{i}"), {"rows": [i]})
    assert len(cache) <= limit


def test_result_cache_reclaims_expired_entries_on_insert(monkeypatch):
    """Bug-8507. Expiry reclaims old answers and preserves newer answers."""
    clock = [100.0]
    monkeypatch.setattr(result_cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    cache = ResultCache(ttl_seconds=10, max_entries=5)
    refreshed, expired, live, new = (
        ("refreshed",), ("expired",), ("live",), ("new",)
    )
    cache.set(refreshed, "old")
    cache.set(expired, "stale")
    clock[0] += 5
    cache.set(live, "still live")
    cache.set(refreshed, "refreshed")
    clock[0] += 5
    cache.set(new, "fresh")
    assert len(cache) == 3
    assert cache.get(live) == "still live"
    assert cache.get(refreshed) == "refreshed"
    assert cache.get(new) == "fresh"
    assert cache.get(expired) is None


def test_size_bound_evicts_nearest_to_expiry_first():
    """The eviction policy removes the entry closest to its TTL deadline
    (oldest insert under uniform TTL), preserving the freshest entries."""
    cache = ResultCache(ttl_seconds=300, max_entries=3)
    k1 = ("m1", "t", "p", "q1")
    k2 = ("m2", "t", "p", "q2")
    k3 = ("m3", "t", "p", "q3")
    k4 = ("m4", "t", "p", "q4")

    cache.set(k1, "first")
    cache.set(k2, "second")
    cache.set(k3, "third")
    # At this point the cache is full (3 entries).
    cache.set(k4, "fourth")
    # k1 was the oldest (nearest to expiry) and should have been evicted.
    assert cache.get(k1) is None, "oldest entry should have been evicted"
    assert cache.get(k4) is not None, "newest entry must be retained"
    assert len(cache) <= 3


def test_max_entries_constructor_parameter():
    """The max_entries parameter controls the bound — a smaller bound means
    fewer entries retained."""
    cache_small = ResultCache(ttl_seconds=60, max_entries=2)
    cache_large = ResultCache(ttl_seconds=60, max_entries=100)

    for i in range(10):
        key = (f"m{i}", "t", "p", f"q{i}")
        cache_small.set(key, i)
        cache_large.set(key, i)

    assert len(cache_small) <= 2
    assert len(cache_large) == 10


class _TraversalCountingStore(MutableMapping):
    """Count entries yielded by key iteration and by the inherited mapping views."""

    def __init__(self, store):
        self._store = store
        self.inspections = 0

    def __iter__(self):
        for key in self._store:
            self.inspections += 1
            yield key

    def __len__(self):
        return len(self._store)

    def __getitem__(self, key):
        return self._store[key]

    def __setitem__(self, key, value):
        self._store[key] = value

    def __delitem__(self, key):
        del self._store[key]

    def popitem(self, *, last=True):
        return self._store.popitem(last=last)


@pytest.mark.parametrize(("expired_count", "spare_slots", "evicted_live"), [
    pytest.param(0, 1, 0, id="spare-capacity"),
    pytest.param(3, 1, 0, id="expired-prefix"),
    pytest.param(0, 0, 1, id="at-entry-limit"),
])
def test_insert_does_not_scan_unrelated_live_answers(
    monkeypatch, expired_count, spare_slots, evicted_live
):
    """Insertion work follows required removals (Bug-17836, Bug-14415)."""
    clock = [100.0]
    monkeypatch.setattr(result_cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    live_keys = [(f"live-{i}",) for i in range(5_000)]
    expired_keys = [(f"expired-{i}",) for i in range(expired_count)]
    cache = ResultCache(
        ttl_seconds=10,
        max_entries=len(live_keys) + expired_count + spare_slots,
        max_bytes=8 * 1024 * 1024,
    )
    store = _TraversalCountingStore(cache._store)
    monkeypatch.setattr(cache, "_store", store)
    for key in expired_keys:
        cache.set(key, "stale")
    clock[0] += 5
    for key in live_keys:
        cache.set(key, "live")
    clock[0] += 5

    store.inspections = 0
    new_key = ("new",)
    cache.set(new_key, "fresh")

    removed = expired_keys + live_keys[:evicted_live]
    # Allow a constant number of visits per removal and to find the live prefix boundary.
    assert store.inspections <= 2 * (len(removed) + 1)
    assert len(cache) == len(live_keys) - evicted_live + 1
    assert all(key not in store for key in removed)
    assert cache.get(new_key) == "fresh"
    assert all(cache.get(key) == "live" for key in live_keys[evicted_live:])


@pytest.mark.parametrize("setting", ["max_entries", "max_bytes"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_cache_bounds_require_positive_integers(setting, value):
    with pytest.raises(ValueError, match="positive integer"):
        ResultCache(**{setting: value})


def test_startup_binds_its_limits_on_the_cache_every_module_holds(monkeypatch):
    """Service start-up configures the one live cache; it never replaces it.

    ``routes`` holds the cache by name. A replacement object left it (and every
    caller that clears or inspects it there) on a dead cache, so an answer
    cached before an update was served after the caller had cleared it.
    """
    from shared.config import bootstrap
    from src.api import query_cache, routes

    live = query_cache._cache
    live.set(("model-1",), {"rows": []})
    monkeypatch.setitem(bootstrap._SNAPSHOT, "result.cache_max_bytes", 64 * 1024)
    try:
        query_cache.configure_result_cache()
        assert query_cache._cache is live and routes._cache is live
        assert live.get(("model-1",)) is None
        live.set(("model-2",), {"rows": [{"payload": "x" * 20_000}]})
        assert live.get(("model-2",)) is None  # over a quarter of the new byte budget
    finally:
        monkeypatch.undo()
        query_cache.configure_result_cache()


def test_byte_budget_retains_newest_answers_and_skips_oversized_results():
    """Bug-13645, Bug-14415. Payload volume limits reuse even below the entry cap."""
    cache = ResultCache(max_entries=100, max_bytes=28_000)
    answers = {
        (f"model-{index}",): {"rows": [{"payload": str(index) * 6_000}]}
        for index in range(5)
    }
    oldest, *newer = answers
    for key, answer in answers.items():
        cache.set(key, answer)

    assert cache.get(oldest) is None
    assert [cache.get(key) for key in newer] == [answers[key] for key in newer]
    cache.set(("export",), {"rows": [{"payload": "x" * 8_000}]})
    assert cache.get(("export",)) is None
    assert [cache.get(key) for key in newer] == [answers[key] for key in newer]


@pytest.mark.parametrize("removal", [
    "replace", "replace_oversized", "get_expired", "insert_expired", "delete", "evict_model", "clear",
])
def test_releasing_cached_answers_restores_byte_capacity(monkeypatch, removal):
    """Bug-13645. Every way to release an answer also releases its byte charge."""
    clock = [100.0]
    monkeypatch.setattr(result_cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    cache = ResultCache(ttl_seconds=10, max_bytes=28_000)
    released = ("export",)
    payload = {"rows": [{"payload": "x" * 6_000}]}
    cache.set(released, payload)
    if removal == "replace":
        cache.set(released, "small replacement")
    elif removal == "replace_oversized":
        cache.set(released, {"rows": [{"payload": "x" * 8_000}]})
    elif removal in {"get_expired", "insert_expired"}:
        clock[0] += 10
        if removal == "get_expired":
            assert cache.get(released) is None
    elif removal == "delete":
        cache.delete(released)
    elif removal == "evict_model":
        cache.evict_model("export")
    else:
        cache.clear()

    keys = [(str(index),) for index in range(4)]
    for key in keys:
        cache.set(key, payload)
    assert [cache.get(key) for key in keys] == [payload] * len(keys)
    assert cache.get(released) == ("small replacement" if removal == "replace" else None)
