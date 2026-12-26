"""Gateway query rate limits and streamed response ceilings."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from src import router_client
from src.router_client import (
    GatewayQueryRateLimitExceeded,
    QueryByteCeilingExceeded,
    _gw_rate_buckets,
    _gw_rate_lock,
    check_gateway_query_rate,
    execute_drill_through,
    execute_query,
)


class TestGatewayQueryRateLimit:
    """Verify per-tenant query rate limiting on the gateway path."""

    @pytest.fixture(autouse=True)
    def _clear_buckets(self):
        """Isolate each test from the module-global bucket state."""
        _gw_rate_buckets.clear()
        yield
        _gw_rate_buckets.clear()

    @pytest.mark.asyncio
    async def test_rate_limit_allows_under_capacity(self):
        """Queries under the capacity pass without error."""
        with patch(
            "src.router_client._query_rate_limit_per_minute", return_value=10
        ):
            # 10 queries should all succeed
            for _ in range(10):
                await check_gateway_query_rate("tenant-a")

    @pytest.mark.asyncio
    async def test_rate_limit_rejects_over_capacity(self):
        """The 11th query in a minute is rejected when capacity is 10."""
        from prometheus_client import REGISTRY

        metric = "tessallite_rate_limit_rejections_total"
        before = REGISTRY.get_sample_value(metric)
        with patch(
            "src.router_client._query_rate_limit_per_minute", return_value=10
        ):
            for _ in range(10):
                await check_gateway_query_rate("tenant-a")
            with pytest.raises(GatewayQueryRateLimitExceeded) as exc_info:
                await check_gateway_query_rate("tenant-a")
            assert REGISTRY.get_sample_value(metric) == before + 1
            assert exc_info.value.retry_after_seconds >= 1
            assert "rate limit exceeded" in str(exc_info.value).lower()

    @pytest.mark.asyncio
    async def test_rate_limit_per_tenant_isolation(self):
        """Each tenant has its own independent bucket."""
        with patch(
            "src.router_client._query_rate_limit_per_minute", return_value=2
        ):
            await check_gateway_query_rate("tenant-a")
            await check_gateway_query_rate("tenant-a")
            # tenant-a exhausted, but tenant-b still has capacity
            await check_gateway_query_rate("tenant-b")
            with pytest.raises(GatewayQueryRateLimitExceeded):
                await check_gateway_query_rate("tenant-a")

    @pytest.mark.asyncio
    async def test_rate_limit_disabled_when_zero(self):
        """A capacity of 0 disables the rate limiter entirely."""
        with patch(
            "src.router_client._query_rate_limit_per_minute", return_value=0
        ):
            for _ in range(1000):
                await check_gateway_query_rate("tenant-a")

    @pytest.mark.asyncio
    async def test_rate_limit_refills_over_time(self):
        """Tokens refill over time (token bucket behaviour)."""
        with patch(
            "src.router_client._query_rate_limit_per_minute", return_value=2
        ):
            await check_gateway_query_rate("tenant-a")
            await check_gateway_query_rate("tenant-a")
            # Exhaust the bucket. Manually advance the bucket's last_refill
            # to simulate elapsed time (60s / 2 = 30s per token).
            async with _gw_rate_lock:
                bucket = _gw_rate_buckets["tenant-a"]
                # Simulate 31 seconds passing
                bucket.last_refill -= 31
            await check_gateway_query_rate("tenant-a")  # should succeed

    @pytest.mark.asyncio
    async def test_new_tenant_does_not_evict_a_live_bucket(self, monkeypatch):
        """Guard tenant capacity without resetting live quotas (Bug-14146)."""
        now = 500.0
        monkeypatch.setattr(router_client, "time", SimpleNamespace(monotonic=lambda: now))
        monkeypatch.setattr(router_client.settings, "GATEWAY_QUERY_RATE_MAX_TENANTS", 1)
        monkeypatch.setattr(router_client, "_query_rate_limit_per_minute", lambda: 1)
        from prometheus_client import REGISTRY

        metric = "tessallite_rate_limit_rejections_total"
        before = REGISTRY.get_sample_value(metric)

        await check_gateway_query_rate("tenant-a")
        with pytest.raises(GatewayQueryRateLimitExceeded):
            await check_gateway_query_rate("tenant-b")
        with pytest.raises(GatewayQueryRateLimitExceeded):
            await check_gateway_query_rate("tenant-a")
        assert REGISTRY.get_sample_value(metric) == before + 2

        now += 60
        await check_gateway_query_rate("tenant-b")


class RouterBody(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.consumed = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.consumed += 1
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.fixture
def router_response(monkeypatch):
    _gw_rate_buckets.clear()
    client = httpx.AsyncClient

    def install(handler, *, ceiling, rate=0):
        monkeypatch.setattr(router_client, "_query_byte_ceiling", lambda: ceiling)
        monkeypatch.setattr(router_client, "_query_rate_limit_per_minute", lambda: rate)
        monkeypatch.setattr(
            router_client.httpx, "AsyncClient",
            lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs),
        )

    yield install
    _gw_rate_buckets.clear()


async def _query():
    return await execute_query("model", "SELECT 1", "tenant", "token")


async def _drill():
    return await execute_drill_through("measure", [], "token", tenant_slug="tenant")


@pytest.mark.asyncio
@pytest.mark.parametrize("run_request, status", [(_query, 200), (_drill, 200), (_query, 503)])
async def test_router_stops_reading_at_the_byte_ceiling(router_response, run_request, status):
    """Guard bounded reads on query and drill-through responses (Bug-14150)."""
    stream = RouterBody([b'{"rows":', b'[' + b'0' * 32, b']}', b'unread chunk'])
    router_response(lambda request: httpx.Response(status, stream=stream), ceiling=16)

    with pytest.raises(QueryByteCeilingExceeded) as exc:
        await run_request()

    assert stream.consumed == 2
    assert stream.closed
    assert exc.value.response_bytes == 41
    assert exc.value.ceiling == 16
    assert "Narrow the query" in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("ceiling", [0, len(b'{"rows":[1]}')])
async def test_router_preserves_a_complete_result_at_the_limit(router_response, ceiling):
    stream = RouterBody([b'{"rows":', b'[1]}'])
    router_response(lambda request: httpx.Response(200, stream=stream), ceiling=ceiling)

    assert await _query() == {"rows": [1]}
    assert stream.closed


@pytest.mark.asyncio
async def test_router_refuses_unexpected_compression_before_reading(router_response):
    stream = RouterBody([b"compressed response"])
    router_response(
        lambda request: httpx.Response(200, stream=stream, headers={"Content-Encoding": "gzip"}),
        ceiling=16,
    )

    with pytest.raises(router_client.QueryRouterError, match="unsupported response encoding"):
        await _query()
    assert stream.consumed == 0
    assert stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("run_request", [_query, _drill])
async def test_tenant_rate_limit_is_checked_before_sending(router_response, run_request):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"rows": []})

    router_response(respond, ceiling=0, rate=1)
    assert await run_request() == {"rows": []}
    with pytest.raises(GatewayQueryRateLimitExceeded):
        await run_request()
    assert len(requests) == 1
