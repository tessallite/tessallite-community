"""Bug-10541 - metadata-only multi-statement messages are answered.

Owner decision 2026-09-30: "allow metadata batches". Npgsql 6+ sends its
start-up type queries as one simple-query message with several statements.
The gateway answers such a message when every statement is served by the
catalogue imitation (which holds no model data). Any message containing a
statement that is not a catalogue statement is refused whole, as before
(Bug-7591), so a data query can never ride along with metadata.

Driven through a real asyncpg client against the real PGWireServer; only
authentication and the model-metadata fetch are faked (as in the Bug-10535
tests).

Test escape: the Bug-7591 refusal had no test at all, and no test sent a
multi-statement message. Guard: this file. Tier: T2.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from src.jdbc.server import PGWireServer, _split_statements

from test_bug10535_lazy_jdbc_catalogue import (
    _clear_caches,  # noqa: F401  (autouse fixture: fresh metadata caches)
    _no_column_warmup,  # noqa: F401  (autouse fixture: statement-path laziness)
    _deferred,
    _listing,
    _trust,
)


def test_split_statements_respects_quotes():
    sql = "SELECT 'a;b' AS x; SELECT $$c;d$$; ; SELECT 3"
    assert _split_statements(sql) == [
        "SELECT 'a;b' AS x", "SELECT $$c;d$$", "SELECT 3",
    ]


async def _with_client(body, *, pooled=False, observe=None):
    asyncpg = pytest.importorskip("asyncpg")
    fetch = AsyncMock(return_value=_listing(_deferred()))
    # A schema-faithful upstream reply lets old-code bypasses fail the actual
    # admission/call assertions, not an incidental AsyncMock iterable error.
    query_router = AsyncMock(return_value={
        "columns": [{"name": "region", "type": "text"}],
        "rows": [{"region": "EU"}], "route_type": "source",
    })

    async def _handle(reader, writer):
        server = PGWireServer()
        if observe is not None:
            observe(server)
        with patch.object(
            server, "_authenticate", new=AsyncMock(side_effect=_trust(server)),
        ), patch("src.jdbc.server.fetch_model_metadata", new=fetch), patch(
            "src.jdbc.server.execute_query", new=query_router,
        ):
            await server.handle_client(reader, writer)

    listener = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    try:
        connect = asyncpg.create_pool if pooled else asyncpg.connect
        pool_options = dict(min_size=1, max_size=1) if pooled else {}
        conn = await connect(
            host="127.0.0.1", port=port, user="u", password="p",
            database="acme-demo", ssl=False, timeout=5,
            **pool_options,
        )
        try:
            await body(conn, asyncpg)
        finally:
            await conn.close()
    finally:
        listener.close()
        await listener.wait_closed()
    return query_router


@pytest.mark.asyncio
async def test_metadata_only_batch_is_answered():
    async def body(conn, _asyncpg):
        # asyncpg's execute() without arguments sends one simple-query message.
        status = await conn.execute(
            "SELECT version();\n"
            "SELECT typname FROM pg_catalog.pg_type WHERE typname = 'int4';\n"
            "SELECT nspname FROM pg_catalog.pg_namespace"
        )
        # The last statement's CommandComplete is the reported status.
        assert status.startswith("SELECT ")
        # The connection is usable afterwards (one ReadyForQuery was sent).
        assert await conn.fetchval("SELECT 1") == 1

    query_router = await _with_client(body)
    query_router.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_pool_reset_reuses_physical_session_and_prepared_statements():
    """Bug-11031. Test escape: isolated RESET and SELECT-only batch guards.
    Guard: unmodified asyncpg release/recheckout over real PGWireServer.
    Tier: T2; no model/source execution or custom reset hook.
    """
    servers, queries = [], []

    def observe(server):
        servers.append(server)
        original = server._handle_query

        async def record(sql, writer):
            queries.append(sql)
            return await original(sql, writer)

        server._handle_query = record

    async def body(pool, _asyncpg):
        async with pool.acquire() as conn:
            pid = conn.get_server_pid()
            assert await conn.fetchval("SELECT 42") == 42
            prepared = await conn.prepare("SELECT 17", name="retained")
            assert await prepared.fetchval() == 17
            await conn.execute("SET app.region = 'EU'")
            await conn.execute("SET LOCAL app.cohort = 'flows'")
            assert servers[0]._effective_session_vars() == {
                "app.region": "EU", "app.cohort": "flows",
            }
        assert servers[0]._effective_session_vars() is None
        assert "retained" in servers[0]._statements
        async with pool.acquire() as conn:
            assert conn.get_server_pid() == pid
            assert await conn.fetchval("SELECT 42") == 42

    router = await _with_client(body, pooled=True, observe=observe)
    assert len(servers) == 1
    assert any("pg_advisory_unlock_all" in q and "UNLISTEN *" in q for q in queries)
    router.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_first", [False, True])
async def test_native_cleanup_with_model_query_refuses_whole_message(cleanup_first):
    servers = []
    cleanup = "RESET ALL; UNLISTEN *"
    data = "SELECT region FROM project1.modely"
    batch = f"{cleanup}; {data}" if cleanup_first else f"{data}; {cleanup}"

    async def body(conn, asyncpg):
        await conn.execute("SET app.region = 'EU'")
        await conn.execute("SET LOCAL app.cohort = 'flows'")
        original = servers[0]._effective_session_vars().copy()
        with pytest.raises(asyncpg.FeatureNotSupportedError) as err:
            await conn.execute(batch)
        assert err.value.sqlstate == "0A000"
        assert servers[0]._effective_session_vars() == original
        assert await conn.fetchval("SELECT 1") == 1

    router = await _with_client(body, observe=servers.append)
    router.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [
    "SELECT version(); SELECT region FROM project1.modely",
    "SELECT region FROM project1.modely; SELECT version()",
])
async def test_batch_with_a_data_statement_is_refused_whole(batch):
    async def body(conn, asyncpg):
        with pytest.raises(asyncpg.PostgresError) as err:
            await conn.execute(batch)
        assert "Multi-statement" in str(err.value)
        assert await conn.fetchval("SELECT 1") == 1

    query_router = await _with_client(body)
    # The data statement never reached the query router.
    query_router.assert_not_awaited()
