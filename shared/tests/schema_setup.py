"""Test-only ORM DDL batching for a freshly created, empty PostgreSQL schema.

Shared by service suites; never used by production migrations. Connections,
transactions, constraints, indexes and per-test schema isolation remain real.
"""
import json
import uuid
from contextlib import asynccontextmanager

import pytest_asyncio
from sqlalchemy import create_mock_engine, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from shared.db.model_write_lock_guard import connection_write_exempt
from shared.db.models import TenantBase


def tenant_tables(table_names):
    """Explicit fixture tables plus their complete, transitive FK dependencies.

    Use for bounded route/ownership or single-table migration tests, never
    whole-model snapshots, migration histories or deletion tests. Every table
    keeps its original ORM columns, indexes and constraints; querying an
    undeclared table fails.
    """
    selected = set()
    pending = [TenantBase.metadata.tables[name] for name in table_names]
    while pending:
        table = pending.pop()
        if table in selected:
            continue
        selected.add(table)
        pending.extend(fk.column.table for fk in table.foreign_keys)
    return [table for table in TenantBase.metadata.tables.values() if table in selected]


async def create_tenant_tables(connection: AsyncConnection, *, tables=None) -> None:
    """Execute the ORM's complete DDL in one PostgreSQL round trip.

    Call only inside a transaction, after CREATE SCHEMA and SET search_path to
    that new schema. SQLAlchemy still generates every table, constraint, index
    and sequence, including deferred cyclic foreign keys. The mock engine is
    only a DDL collector: all statements execute on REAL PostgreSQL through
    the caller's asyncpg connection, in its existing transaction.

    By default create the full schema. Bounded tests may name their fixture's
    tables explicitly; all transitive FK dependencies are included automatically.
    No table-existence probes are needed in a brand-new schema. Do not cache
    the DDL: tests/imports can attach sequences or other objects to metadata.
    Each caller still owns a fresh schema, data, connections and cleanup.
    """
    assert connection.dialect.name == "postgresql"
    assert connection.dialect.driver == "asyncpg"
    assert connection.in_transaction()
    statements = []

    def collect(statement, *args, **kwargs):
        statements.append(str(statement.compile(dialect=connection.dialect)))

    collector = create_mock_engine("postgresql+asyncpg://", collect)
    TenantBase.metadata.create_all(
        collector, checkfirst=False,
        tables=None if tables is None else tenant_tables(tables),
    )
    raw = await connection.get_raw_connection()
    await raw.driver_connection.execute(";\n".join(statements))


_REUSABLE_SCHEMAS: dict[str, str] = {}


async def reusable_tenant_schema(connection: AsyncConnection, prefix: str) -> str:
    """A schema holding every tenant table, empty, built once per test process.

    Creating the full tenant DDL costs several seconds; emptying the tables of
    an existing schema costs a fraction of one. The first call for *prefix*
    creates the schema and its tables; each later call truncates every table in
    it (identities restarted), drops the tables and views a test created itself,
and returns the same name. A test therefore still
    starts on empty tables with every constraint and index real. The caller
    must not drop the schema; it is dropped when the process exits. Call inside
    a transaction; the search_path is set to the schema.
    """
    assert connection.in_transaction()
    schema = _REUSABLE_SCHEMAS.get(prefix)
    if schema is None:
        schema = f"{prefix}_{uuid.uuid4().hex}"
        await connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        await connection.exec_driver_sql(f'SET search_path TO "{schema}"')
        await create_tenant_tables(connection)
        _REUSABLE_SCHEMAS[prefix] = schema
        _drop_at_exit(str(connection.engine.url.render_as_string(hide_password=False)), schema)
        return schema
    await connection.exec_driver_sql(f'SET search_path TO "{schema}"')
    await empty_reused_schema(connection, schema)
    return schema


def _drop_at_exit(url: str, schema: str) -> None:
    import asyncio
    import atexit

    async def _drop() -> None:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await engine.dispose()

    def _run() -> None:
        try:
            asyncio.run(_drop())
        except Exception:  # noqa: BLE001 - best effort; the test database is disposable
            pass

    atexit.register(_run)


async def schema_catalog(connection, schema):
    """Physical definitions, independent of search_path and sequence positions."""
    queries = (
        """SELECT c.relname, c.relkind::text FROM pg_class c
           JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = :schema ORDER BY 1, 2""",
        """SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
                  a.attnotnull, pg_get_expr(d.adbin, d.adrelid)
           FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
           JOIN pg_namespace n ON n.oid = c.relnamespace
           LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
           WHERE n.nspname = :schema AND c.relkind = 'r'
             AND a.attnum > 0 AND NOT a.attisdropped ORDER BY 1, a.attnum""",
        """SELECT c.relname, k.conname, k.contype, pg_get_constraintdef(k.oid)
           FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
           JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = :schema ORDER BY 1, 2""",
        """SELECT tablename, indexname, indexdef FROM pg_indexes
           WHERE schemaname = :schema ORDER BY 1, 2""",
        """SELECT sequencename, data_type::text, start_value, min_value,
                  max_value, increment_by, cycle, cache_size FROM pg_sequences
           WHERE schemaname = :schema ORDER BY 1""",
        """SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid)
           FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
           JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = :schema AND NOT t.tgisinternal ORDER BY 1, 2""",
    )
    # Six independent catalog reads, one round trip. json (not jsonb) retains
    # the SELECT column order; every physical field above is still compared.
    statement = "SELECT " + ", ".join(
        f"(SELECT json_agg(catalog_row) FROM ({query}) AS catalog_row)"
        for query in queries
    )
    catalogs = (await connection.execute(text(statement), {"schema": schema})).one()
    result = []
    for rows in catalogs:
        if isinstance(rows, str):
            rows = json.loads(rows)
        result.append([
            tuple(value.replace(schema, "<schema>") if isinstance(value, str)
                  else value for value in row.values())
            for row in rows or []
        ])
    return result


async def delete_all_rows(conn, schema, names):
    """Delete every row of the named tables; returns their qualified names."""
    quote = conn.dialect.identifier_preparer.quote_identifier
    qualified = [f'{quote(schema)}.{quote(name)}' for name in names]
    # One statement: PostgreSQL checks non-deferrable FKs at statement end,
    # including cycles. No disabled constraints, per-table TRUNCATE/rewrite,
    # or assumed cascade coverage.
    deletes = ", ".join(
        f"d{i} AS (DELETE FROM {table})"
        for i, table in enumerate(qualified)
    )
    with connection_write_exempt(conn.sync_connection, "reset an isolated test schema"):
        await conn.execute(text(f"WITH {deletes} SELECT 1"))
    return qualified


async def empty_reused_schema(conn, schema, *, preserve_tables=()):
    """Return a schema a test also put its own tables in to the empty product tables.

    For tests that create source tables beside the product tables, which the
    pool below refuses. The product tables are emptied; everything else the
    previous case created is dropped, except for explicitly retained setup tables.
    """
    product = set(TenantBase.metadata.tables)
    quote = conn.dialect.identifier_preparer.quote_identifier
    for name in (await conn.execute(text(
            "SELECT table_name FROM information_schema.views WHERE table_schema = :schema"),
            {"schema": schema})).scalars().all():
        await conn.execute(text(f'DROP VIEW IF EXISTS {quote(schema)}.{quote(name)} CASCADE'))
    present = (await conn.execute(text(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = :schema AND table_type = 'BASE TABLE'"), {"schema": schema})).scalars().all()
    for name in present:
        if name not in product and name not in preserve_tables:
            await conn.execute(text(f'DROP TABLE IF EXISTS {quote(schema)}.{quote(name)} CASCADE'))
    await delete_all_rows(conn, schema, [name for name in present if name in product])


class TenantSchemaPool:
    """Reuse only physical DDL; each borrower gets an empty, committed schema.

    Opt-in for data tests, never migrations or intentional DDL mutations. No
    connection/session is shared between cases and no commit becomes a savepoint.
    Nested/concurrent borrowers get different schemas. Cleanup runs with normal
    constraints/triggers enabled, and fails closed on structural drift or rows
    left behind. Engine lifetime is bounded to one call/event loop.
    """

    def __init__(self):
        self._available = {}
        self._owned = []

    @asynccontextmanager
    async def schema(self, db_url, *, tables=None):
        key = (db_url, None if tables is None else tuple(sorted(tables)))
        available = self._available.setdefault(key, [])
        engine = create_async_engine(db_url)
        try:
            if available:
                schema, catalog = available.pop()
            else:
                schema = f"test_reusable_{uuid.uuid4().hex}"
                self._owned.append((db_url, schema))
                async with engine.begin() as conn:
                    await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                    await conn.execute(text(f'SET LOCAL search_path TO "{schema}"'))
                    await create_tenant_tables(conn, tables=tables)
                    await conn.execute(text('SET LOCAL search_path TO pg_catalog'))
                    catalog = await schema_catalog(conn, schema)
            try:
                yield schema
            finally:
                async with engine.begin() as conn:
                    await conn.execute(text("SET LOCAL lock_timeout = '5s'"))
                    await conn.execute(text('SET LOCAL search_path TO pg_catalog'))
                    assert await schema_catalog(conn, schema) == catalog, (
                        "Reusable fixture changed schema definitions; use a fresh schema"
                    )
                    names = [name for name, kind in catalog[0] if kind == "r"]
                    qualified = await delete_all_rows(conn, schema, names)
                    remains = " OR ".join(f"EXISTS (SELECT 1 FROM {t})" for t in qualified)
                    assert not (await conn.execute(text(f"SELECT {remains}"))).scalar_one(), (
                        "Reusable fixture leaked rows"
                    )
                    await conn.execute(text("""
                        SELECT setval(c.oid::regclass, s.seqstart, false)
                        FROM pg_sequence s JOIN pg_class c ON c.oid = s.seqrelid
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = :schema
                    """), {"schema": schema})
                available.append((schema, catalog))
        finally:
            await engine.dispose()

    async def close(self):
        try:
            for db_url, schema in self._owned:
                engine = create_async_engine(db_url)
                try:
                    async with engine.begin() as conn:
                        await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
                finally:
                    await engine.dispose()
        finally:
            self._owned.clear()
            self._available.clear()


@pytest_asyncio.fixture(scope="session")
async def tenant_schema_pool():
    """Opt-in physical DDL reuse with empty data and real commits per case."""
    pool = TenantSchemaPool()
    try:
        yield pool
    finally:
        await pool.close()
