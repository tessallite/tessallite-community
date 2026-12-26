import pytest

from shared.semantic.aggregate_model_query import _compile_build_query


@pytest.mark.asyncio
async def test_composed_aggregate_build_points_to_operand_aggregates(monkeypatch):
    from shared.named_query.compilation import NamedQueryRouteRefusedError

    async def composite_explain(*args, **kwargs):
        raise NamedQueryRouteRefusedError("refused", route_type="composite")

    monkeypatch.setattr("shared.named_query.compilation.compile_named_query_sql", composite_explain)
    with pytest.raises(ValueError, match="build an aggregate for each governed operand query"):
        await _compile_build_query("model-id", "SELECT SUM(a) FROM model", "token")


@pytest.mark.asyncio
async def test_bug_10532_refusal_is_decided_by_route_type_not_message(monkeypatch):
    """A message that merely mentions the composite route is not the typed
    refusal and passes through unchanged; another refused route is re-raised."""
    from shared.named_query.compilation import NamedQueryRouteRefusedError

    async def plain(*args, **kwargs):
        raise ValueError("route_type='composite' appears in this text only")

    monkeypatch.setattr("shared.named_query.compilation.compile_named_query_sql", plain)
    with pytest.raises(ValueError, match="appears in this text only"):
        await _compile_build_query("model-id", "SELECT 1", "token")

    async def pocket(*args, **kwargs):
        raise NamedQueryRouteRefusedError("refused pocket", route_type="pocket")

    monkeypatch.setattr("shared.named_query.compilation.compile_named_query_sql", pocket)
    with pytest.raises(NamedQueryRouteRefusedError, match="refused pocket"):
        await _compile_build_query("model-id", "SELECT 1", "token")
