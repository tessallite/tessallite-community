"""Tenant schema provisioning that knows which schemas it created.

Bug-9310: ``create_tenant`` commits the ``{slug}_meta`` / ``{slug}_aggregates``
schemas on their own connection before the tenant row and its audit event are
committed. When that later commit failed, the empty schemas stayed behind with
no tenant to own them.

The compensation removes only what the failed attempt itself created:

* a schema that already existed is reused, as before, and never dropped — a
  plain ``CREATE SCHEMA`` (not ``IF NOT EXISTS``) tells the two apart, so of two
  concurrent attempts only the one whose statement created it owns it;
* the drop is ``RESTRICT``, so Postgres itself refuses to remove a schema that
  holds any object; such a schema is left in place and logged for recovery.
"""
from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from shared.connector_qualify import safe_ident

logger = logging.getLogger(__name__)

_DUPLICATE_SCHEMA = "42P06"


def tenant_schema_names(slug: str) -> list[str]:
    return [f"{slug}_meta", f"{slug}_aggregates"]


def _sqlstate(exc: DBAPIError) -> str | None:
    orig = exc.orig
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


async def create_tenant_schemas(db_url: str, slug: str) -> list[str]:
    """Create the tenant's schemas; return the ones THIS call created.

    If creating a later schema fails, the ones this call already created are
    released before the error propagates.
    """
    created: list[str] = []
    engine = create_async_engine(db_url, echo=False)
    try:
        for name in tenant_schema_names(slug):
            try:
                async with engine.begin() as conn:
                    await conn.execute(text(f"CREATE SCHEMA {safe_ident(name)}"))
            except DBAPIError as exc:
                if _sqlstate(exc) != _DUPLICATE_SCHEMA:
                    raise
                continue
            created.append(name)
    except Exception:
        await _drop_empty(engine, created)
        raise
    finally:
        await engine.dispose()
    return created


async def release_tenant_schemas(db_url: str, created: list[str]) -> list[str]:
    """Drop the schemas a failed attempt created; return any left in place."""
    if not created:
        return []
    engine = create_async_engine(db_url, echo=False)
    try:
        return await _drop_empty(engine, created)
    finally:
        await engine.dispose()


async def _drop_empty(engine, names: list[str]) -> list[str]:
    left: list[str] = []
    for name in names:
        try:
            async with engine.begin() as conn:
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {safe_ident(name)} RESTRICT"))
        except Exception as exc:
            left.append(name)
            logger.error(
                "Tenant provisioning failed and schema %s could not be removed "
                "(%s); it needs manual recovery.", name, type(exc).__name__,
            )
    return left
