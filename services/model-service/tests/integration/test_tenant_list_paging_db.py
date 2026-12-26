"""Real PostgreSQL: the system administrator's tenant list is bounded per
request yet reaches every tenant, and its search covers the whole collection.

Covers Bug-14895 and Bug-18864.
"""
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.models import SystemBase, SystemTenant
from src.api import tenants
from .test_versioning_consistency_db import _DB_URL

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]

_TENANTS = {
    "alpha": "Alpha team",
    "bravo": "Bravo team",
    "charlie": "Charlie team",
    "delta": "North West",
    "echo": "North_West",
}


async def test_pages_reach_every_tenant_and_search_finds_one_beyond_the_first_page():
    registry = f"tenant_registry_{uuid.uuid4().hex}"
    boot = create_async_engine(_DB_URL)
    engine = create_async_engine(
        _DB_URL, execution_options={"schema_translate_map": {"tess_system": registry}},
    )
    try:
        async with boot.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{registry}"'))
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: SystemBase.metadata.create_all(
                sync, tables=[SystemTenant.__table__],
            ))
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            db.add_all([
                SystemTenant(
                    slug=slug, display_name=name, encrypted_db_url=b"unused",
                    db_schema_prefix=slug, is_active=True,
                )
                for slug, name in _TENANTS.items()
            ])
            await db.commit()

            async def page(offset, search=""):
                rows = await tenants.list_tenants(
                    limit=2, offset=offset, search=search, sys_db=db, _admin=None,
                )
                return [row.slug for row in rows]

            pages = [await page(0), await page(2), await page(4)]
            assert pages == [["alpha", "bravo"], ["charlie", "delta"], ["echo"]]

            # A tenant past the first page is found by slug, case-insensitively.
            assert await page(0, "ECH") == ["echo"]
            # Display names are searched, and an underscore matches only itself.
            assert await page(0, "north_") == ["echo"]
            assert await page(0, "north") == ["delta", "echo"]
            assert await page(0, "%") == []
    finally:
        await engine.dispose()
        async with boot.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{registry}" CASCADE'))
        await boot.dispose()
