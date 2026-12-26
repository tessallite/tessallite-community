"""Calendar relations on disposable sources with session-relative readers."""
from contextlib import asynccontextmanager, AsyncExitStack
from datetime import date
import os
import uuid

from shared.artifact_target_binding import physical_table_storage_key
from shared.connector_qualify import quote_table_ref
from shared.semantic.calendar_build import emit_calendar_build
from shared.source_executor import execute_source_ddl, execute_source_sql


def reader_credentials(engine):
    if engine == "redshift":
        creds = {
            "host": os.environ.get("ACCEPTANCE_REDSHIFT_HOST"),
            "port": int(os.environ.get("ACCEPTANCE_REDSHIFT_PORT", "5439")),
            "database": os.environ.get("ACCEPTANCE_REDSHIFT_DATABASE"),
            "user": os.environ.get("ACCEPTANCE_REDSHIFT_USER"),
            "password": os.environ.get("ACCEPTANCE_REDSHIFT_PASSWORD"),
        }
    elif engine == "sqlserver":
        creds = {
            "host": os.environ.get("ACCEPTANCE_SQLSERVER_HOST"),
            "port": int(os.environ.get("ACCEPTANCE_SQLSERVER_PORT", "1433")),
            "database": os.environ.get("ACCEPTANCE_SQLSERVER_DATABASE", "master"),
            "username": os.environ.get("ACCEPTANCE_SQLSERVER_USER"),
            "password": os.environ.get("ACCEPTANCE_SQLSERVER_PASSWORD"),
        }
        if os.environ.get("ACCEPTANCE_SQLSERVER_DRIVER"):
            creds["driver"] = os.environ.get("ACCEPTANCE_SQLSERVER_DRIVER")
    else:
        raise ValueError(engine)
    return creds


def reader_config(engine):
    """Accept a disposable SQL Server's own certificate when the run says so."""
    trust = engine == "sqlserver" and os.environ.get("ACCEPTANCE_SQLSERVER_TRUST_SERVER_CERTIFICATE") == "1"
    return {"encrypt": True, "trust_server_certificate": True} if trust else {}


@asynccontextmanager
async def calendar_relations(connection, schema, session):
    """Create distinct dated rows in the session and alternate schemas."""
    engine = connection.connection_type
    leaf = "cal_" + uuid.uuid4().hex
    alternate = f"{schema}.{leaf}"
    fallback = f"{'dbo' if engine == 'sqlserver' else 'public'}.{leaf}"
    target, other = (fallback, alternate) if engine == "sqlserver" else (alternate, fallback)
    connection.config = {**connection.config, "schema": schema}

    async def key(name, **kwargs):
        return await physical_table_storage_key(
            connection, name, tenant_session=session, tenant_id=session.info["tenant_id"], **kwargs,
        )

    async def dates(name):
        rows, _ = await execute_source_sql(
            connection, f"SELECT date_key FROM {quote_table_ref(engine, name)} ORDER BY date_key",
            tenant_session=session,
        )
        return [str(row["date_key"])[:10] for row in rows]

    async with AsyncExitStack() as cleanup:
        for name in (fallback, alternate):
            month = 1 if name == target else 2
            start, end = date(2025, month, 1), date(2025, month, 2)
            build = emit_calendar_build(engine, name, start, end)
            slot = await key(name, allow_missing=True)
            await execute_source_ddl(connection, build.create, tenant_session=session)
            cleanup.push_async_callback(execute_source_ddl, connection, build.drop, tenant_session=session)
            await execute_source_ddl(connection, build.fill, tenant_session=session)
            assert slot == await key(name)
            if name == fallback:
                assert await key(leaf) == slot
                assert await dates(leaf) == [start.isoformat(), end.isoformat()]
        assert await key(leaf, registered=True) == await key(target) != await key(other)
        assert await dates(target) == ["2025-01-01", "2025-01-02"]
        assert await dates(other) == ["2025-02-01", "2025-02-02"]
        yield leaf, target, other, dates
