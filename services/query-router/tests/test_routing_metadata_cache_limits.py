from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shared.config import bootstrap
from src.routing import aggregate_matcher, aggregate_population, pocket_matcher
from src.routing.pocket_population import ModelJoinGraph
from src.semantic import snapshot_resolver


pytestmark = pytest.mark.real_population_resolvers


@pytest.mark.parametrize(
    ("setting", "owner", "load", "clear"),
    [
        (
            "canonical_dimensions",
            aggregate_matcher,
            lambda model, db: aggregate_matcher._get_canonical_dims_cached(
                SimpleNamespace(model=model), db,
            ),
            aggregate_matcher.invalidate_canonical_dim_cache,
        ),
        (
            "pocket_model_tables",
            pocket_matcher,
            pocket_matcher._load_model_table_identifiers,
            pocket_matcher.invalidate_model_table_cache,
        ),
        (
            "pocket_join_graph",
            pocket_matcher,
            pocket_matcher._load_model_join_graph,
            pocket_matcher.invalidate_model_join_graph_cache,
        ),
        (
            "aggregate_object_index",
            aggregate_population,
            lambda model, db: aggregate_population.load_aggregate_object_index(
                model, db, graph=ModelJoinGraph(table_ids=frozenset({"sales"})),
                table_id_by_uda_id={},
            ),
            aggregate_population.invalidate_aggregate_population_cache,
        ),
    ],
)
@pytest.mark.asyncio
async def test_metadata_is_reloaded_after_configured_expiry_and_eviction(
    monkeypatch, setting, owner, load, clear,
):
    """Bug-13651. Expiry and capacity control when a snapshot must be read again."""
    clock = [100.0]
    monkeypatch.setattr(owner, "_time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setitem(bootstrap._SNAPSHOT, f"query.cache_{setting}_ttl_seconds", 2)
    monkeypatch.setitem(bootstrap._SNAPSHOT, f"query.cache_{setting}_max_entries", 1)
    shape = SimpleNamespace(
        tables_by_id={"sales": {"physical_name": "public.sales", "table_type": "fact"}},
        columns_by_id={}, join_rows=[], user_defined_attribute_rows=[],
        dimensions=[], measures=[], hierarchy_rows=[],
    )
    read = AsyncMock(return_value=shape)
    monkeypatch.setattr(snapshot_resolver, "resolve_deployed_shape", read)
    sales = SimpleNamespace(id="sales", slug="sales", deployed_version_id="v1", deploy_epoch=1)
    orders = SimpleNamespace(id="orders", slug="orders", deployed_version_id="v1", deploy_epoch=1)
    db = AsyncMock()

    clear()
    try:
        first = await load(sales, db)
        clock[0] += 1
        assert await load(sales, db) == first
        assert read.await_count == 1
        clock[0] += 1
        assert await load(sales, db) == first
        assert read.await_count == 2
        await load(orders, db)
        assert await load(sales, db) == first
        assert read.await_count == 4
        db.execute.assert_not_awaited()
    finally:
        clear()
