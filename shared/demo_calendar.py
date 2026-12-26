"""Populate demo calendar variants from the actual base calendar dates."""
from __future__ import annotations

import asyncio
import os
import sys

import asyncpg

from shared.semantic.calendar_dialects import nrf_retail_445_fields


async def load_calendar_variants(conn: asyncpg.Connection, sql: str, *, community: bool) -> None:
    """Run in the fixture transaction so coverage failures roll back every variant."""
    binding = "SET search_path TO demo_data;"
    if sql.count(binding) != 1:
        raise ValueError("Missing or ambiguous demo calendar schema binding")
    if community:
        sql = sql.replace(binding, "SET search_path TO modely_source;")
    ddl, separator, coverage = sql.partition("-- populate retail calendar here")
    if not separator or not coverage.strip():
        raise ValueError("Missing calendar coverage checks")
    await conn.execute(ddl)
    dates = await conn.fetch("SELECT date_key FROM calendar")
    await conn.copy_records_to_table(
        "cal_retail_445",
        columns=("date_key", "retail_year", "retail_quarter", "retail_period", "retail_week"),
        records=((day, *nrf_retail_445_fields(day)) for (day,) in dates),
    )
    await conn.execute(coverage)


async def _local_install() -> None:
    """Run in the selected local Core container with its own PostgreSQL settings."""
    sql = sys.stdin.read()
    dsn = os.environ["SYSTEM_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            await load_calendar_variants(conn, sql, community=False)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(_local_install())
