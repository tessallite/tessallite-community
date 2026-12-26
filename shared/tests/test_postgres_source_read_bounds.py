"""A PostgreSQL source read stops at its caps, and a read-only read cannot write.

Bug-13786: the plain source read accepted a row and a byte cap and dropped
both on every connector except BigQuery, so a raw modelling statement on
PostgreSQL was read whole into memory. Bug-14251: the raw modelling read ran
in a writable transaction, so a SELECT of a function with side effects wrote
to the source.

The PostgreSQL executor runs against the job's real PostgreSQL; nothing on the
read path is replaced.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url

from shared import source_executor
from shared.db import session as db_session
from shared.security.credential_crypto import encrypt_json
from shared.source_executor import SourceResultTooLargeError, _ResultBudget
from shared.source_pool import close_all_pools, reset_pool_manager_state


def _dsn() -> dict:
    url = make_url(db_session.settings.SYSTEM_DATABASE_URL)
    return {
        "host": url.host, "port": url.port or 5432, "database": url.database,
        "user": url.username, "password": url.password,
    }


@pytest_asyncio.fixture
async def source():
    dsn = _dsn()
    admin = await asyncpg.connect(**dsn)
    sequence = f"read_bounds_{uuid.uuid4().hex}"
    await admin.execute(f'CREATE SEQUENCE "{sequence}"')
    connection = SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), connection_type="postgresql", config={},
        encrypted_credentials=encrypt_json(dsn),
    )
    try:
        yield connection, admin, sequence
    finally:
        try:
            await close_all_pools()
        finally:
            reset_pool_manager_state()
            await admin.execute(f'DROP SEQUENCE IF EXISTS "{sequence}"')
            await admin.close()


async def _read(connection, sql, **options):
    return await source_executor._execute_pg(connection, sql, tenant_slug="read-bounds", **options)


@pytest.mark.asyncio
@pytest.mark.parametrize(("budget", "refusal"), [
    (_ResultBudget(10, None), "exceeds 10 rows"),
    (_ResultBudget(None, 2_000), "bytes in memory"),
])
async def test_a_capped_read_stops_at_the_cap(source, budget, refusal):
    connection, _admin, _sequence = source
    with pytest.raises(SourceResultTooLargeError, match=refusal):
        await _read(connection, "SELECT n, repeat('x', 100) AS t FROM generate_series(1, 100000) AS n",
                    budget=budget)
    rows, columns = await _read(connection, "SELECT n FROM generate_series(1, 10) AS n",
                                budget=_ResultBudget(10, None))
    assert columns == ["n"] and [row["n"] for row in rows] == list(range(1, 11))


@pytest.mark.asyncio
async def test_a_read_only_read_cannot_write_through_a_function(source):
    connection, admin, sequence = source
    statement = f"SELECT nextval('\"{sequence}\"') AS n"
    with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
        await _read(connection, statement, read_only=True)
    assert await admin.fetchval(f'SELECT is_called FROM "{sequence}"') is False
    rows, _columns = await _read(connection, statement)
    assert rows == [{"n": 1}]
