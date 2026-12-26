"""Reset mechanics called only after a seed adapter's explicit destructive gates.

Adapters own allowed slugs, protected configuration and migration-path layout.
This module owns storage operations and their fixed ordering; it has no CLI.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from sqlalchemy import delete, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from shared.auth.browser_logout import retire_tenant_locators
from shared.config.settings import get_settings
from shared.connector_qualify import safe_ident
from shared.db.models import SystemSetting, SystemTenant
from shared.db.session import evict_tenant_engine
from shared.refresh_lock_core import lock_id


_LOCK_NOT_AVAILABLE = "55P03"


class TenantBusyError(RuntimeError):
    """Work in progress kept the tenant's locks; the reset changed nothing."""


def _encrypt(url: str, key: str) -> bytes:
    return Fernet(key.encode()).encrypt(url.encode())


async def _drop_and_recreate_schemas(conn, slug: str) -> None:
    meta = safe_ident(f"{slug}_meta")
    aggregates = safe_ident(f"{slug}_aggregates")
    await conn.execute(text(f"DROP SCHEMA IF EXISTS {meta} CASCADE"))
    await conn.execute(text(f"DROP SCHEMA IF EXISTS {aggregates} CASCADE"))
    await conn.execute(text(f"CREATE SCHEMA {meta}"))
    await conn.execute(text(f"CREATE SCHEMA {aggregates}"))


def run_tenant_migrations(slug: str, connection: Connection, *, alembic_ini: Path) -> None:
    """Run Alembic on the reset transaction so a failed upgrade rolls it back."""
    config = Config(str(alembic_ini))
    config.attributes.update(connection=connection, migrate_mode="tenant", tenant_slug=slug)
    command.upgrade(config, "tenant@head")


async def check_reset_provenance(conn, slug: str, *, builtin_demo: bool) -> None:
    existing = (await conn.execute(
        select(SystemTenant.is_builtin_demo).where(SystemTenant.slug == slug).with_for_update()
    )).scalar_one_or_none()
    if existing is not None and bool(existing) != builtin_demo:
        raise ValueError("Refusing to reset tenant: built-in demo provenance does not match")


async def _retire_demo_sessions(conn, slug: str) -> int:
    """Advance past every issued account version, even after an empty reseed."""
    key = f"demo_seed.token_version.{slug}"
    previous = await conn.scalar(select(SystemSetting.value_json).where(SystemSetting.key == key))
    version = previous["version"] if previous is not None else 0
    users = f"{safe_ident(f'{slug}_meta')}.local_users"
    if await conn.scalar(text("SELECT to_regclass(:table)"), {"table": users}) is not None:
        # Prevent a concurrent account change from minting a later version
        # between this read and the schema replacement.
        await conn.execute(text(f"LOCK TABLE {users} IN ACCESS EXCLUSIVE MODE"))
        version = max(version, await conn.scalar(text(f"SELECT max(token_version) FROM {users}")) or 0)
    version += 1
    value = {"version": version}
    await conn.execute(pg_insert(SystemSetting).values(key=key, value_json=value)
                       .on_conflict_do_update(index_elements=[SystemSetting.key], set_={"value_json": value}))
    await retire_tenant_locators(conn, slug)
    return version


async def reset_tenant_storage(
    slug: str, db_url: str, key: str, display_name: str,
    *, migrate: Callable[[str, Connection], None], log_prefix: str,
    builtin_demo: bool = False,
    initialize: Callable[[Connection, int], None] | None = None,
) -> int:
    """Replace the row, schemas, and migration ledger in one database transaction.

    A lock held by a request in progress is awaited for a limited time, because
    new requests for the tenant queue behind the reset. ``TenantBusyError`` then
    leaves the tenant as it was.
    """
    engine = create_async_engine(db_url, echo=False)
    try:
        async with engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                await conn.execute(
                    text("SELECT set_config('lock_timeout', :timeout, true)"),
                    {"timeout": f"{get_settings().MODEL_DEFINITION_LOCK_TIMEOUT_SECONDS}s"},
                )
                # Shares the provisioning API's lock, including when the row
                # does not exist yet. A customer create cannot race this reset.
                await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"),
                                   {"key": lock_id(f"tenant:provision:{slug}")})
                # Take the migration lock that readiness checks share before any
                # schema lock, so a concurrent request cannot deadlock the reset.
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_name, 0))"),
                    {"lock_name": f"tessallite:alembic:{slug}_meta"},
                )
            await check_reset_provenance(conn, slug, builtin_demo=builtin_demo)
            token_version = (
                await _retire_demo_sessions(conn, slug) if builtin_demo or initialize is not None else 0
            )
            print(f"{log_prefix} step 1/4 — delete existing tenant row (if any)")
            await conn.execute(delete(SystemTenant).where(SystemTenant.slug == slug))
            print(f"{log_prefix} step 2/4 — drop and recreate schemas")
            await _drop_and_recreate_schemas(conn, slug)
            print(f"{log_prefix} step 3/4 — insert fresh tenant row")
            await conn.execute(insert(SystemTenant).values(
                slug=slug,
                display_name=display_name,
                encrypted_db_url=_encrypt(db_url, key),
                db_schema_prefix=slug,
                is_active=True,
                is_builtin_demo=builtin_demo,
            ))
            print(f"{log_prefix} step 4/4 — run alembic tenant@head")
            await conn.run_sync(lambda sync_conn: migrate(slug, sync_conn))
            if initialize is not None:
                await conn.run_sync(initialize, token_version)
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
            raise
        raise TenantBusyError(
            f"Tenant '{slug}' is in use, so it was not reset and nothing changed. Wait for its running "
            "queries, refreshes or imports to end, or restart the services, then run the reset again."
        ) from exc
    finally:
        await engine.dispose()
    await evict_tenant_engine(slug)
    return token_version
