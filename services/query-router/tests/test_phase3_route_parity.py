"""Linked facts use ordinary suitability routing and source grain preservation."""
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest

from src.routing import router as router_mod


@pytest.mark.asyncio
async def test_linked_multi_fact_uses_ordinary_routing_and_preserves_only_source(monkeypatch):
    bound = SimpleNamespace(
        logical_query=SimpleNamespace(),
        model=SimpleNamespace(id=uuid4(), source_update_epoch=0),
    )
    decisions = {
        route: SimpleNamespace(route_type=route, rewritten_query="FLAT", target_dialect="postgres")
        for route in ("source", "aggregate", "pocket")
    }

    async def fake_route(*_args, **kwargs):
        assert "exact_source_only" not in kwargs
        return decisions[_args[3] or "source"]

    async def fake_preserve(_bound, _db, routed):
        assert routed.route_type == "source"
        return "EXACT"

    monkeypatch.setattr(
        "src.rewrite.fact_grain_sql.selected_group_requires_exact_grain",
        lambda _bound: True,
    )
    monkeypatch.setattr(
        "src.rewrite.fact_grain_sql.preserve_bound_measure_row_grain",
        fake_preserve,
    )
    monkeypatch.setattr(router_mod, "_route_query", fake_route)

    default = await router_mod.route_query(bound, AsyncMock(), force_route=None)
    assert default.rewritten_query == "EXACT"
    source = await router_mod.route_query(bound, AsyncMock(), force_route="source")
    assert source.rewritten_query == "EXACT"
    aggregate = await router_mod.route_query(bound, AsyncMock(), force_route="aggregate")
    assert aggregate.rewritten_query == "FLAT"
    pocket = await router_mod.route_query(bound, AsyncMock(), force_route="pocket")
    assert pocket.rewritten_query == "FLAT"
