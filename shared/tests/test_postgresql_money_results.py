"""PostgreSQL money leaves the source executor as an exact number, not display text."""
from __future__ import annotations

from decimal import Context, Decimal, localcontext

import asyncpg
import pytest

from shared import source_pool
from shared.source_executor import _fetch_pg_records_with_columns
from shared.tests.real_pg import require_real_pg_urls


@pytest.mark.asyncio
@pytest.mark.parametrize("monetary", [None, "C"])
async def test_money_results_are_exact_decimals_in_the_server_scale(monetary):
    """Pooled connections return money as the server's own numeric value (Bug-16776, Bug-17355)."""
    (url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    conn = await asyncpg.connect(
        url.replace("postgresql+asyncpg://", "postgresql://"),
        server_settings={"lc_monetary": monetary} if monetary else None,
    )
    try:
        await source_pool._init_connection(conn)
        types: dict[str, str] = {}
        records, columns = await _fetch_pg_records_with_columns(
            conn,
            "SELECT CAST(n AS money) AS amount, CAST(CAST(n AS money) AS numeric) AS exact, "
            "SUM(CAST(n AS money)) OVER () AS total, "
            "CAST(SUM(CAST(n AS money)) OVER () AS numeric) AS exact_total "
            "FROM (VALUES (12.34), (-1234.56), (0), (NULL)) AS v(n)",
            column_types=types,
        )
        assert columns == ["amount", "exact", "total", "exact_total"]
        assert types["amount"] == "money"
        for record in records:
            for value, expected in ((record["amount"], record["exact"]), (record["total"], record["exact_total"])):
                if expected is None:
                    assert value is None
                    continue
                # Same value and the same number of fraction digits as the server's own cast.
                assert isinstance(value, Decimal) and str(value) == str(expected)

        # A bound parameter is rounded once to the server's money scale, exactly as
        # the server converts the same numeric, including just either side of a half unit.
        digits = await conn.fetchval("SELECT scale((0::money)::numeric)")
        with localcontext(Context(prec=80)):
            half = Decimal(5).scaleb(-digits - 1)
            tiny = Decimal("1e-34")
            largest = Decimal(2**63 - 1).scaleb(-digits)
            smallest = Decimal(-(2**63)).scaleb(-digits)
            values = (
                1 + half - tiny, -(1 + half - tiny), 1 + half, -(1 + half), 1 + half + tiny,
                largest, smallest, largest + half - tiny, smallest - half + tiny,
            )
            out_of_range = (largest + half, smallest - half)
        for value in (*values, Decimal("-12.345"), None):
            bound = await conn.fetchval("SELECT CAST($1::money AS numeric)", value)
            native = await conn.fetchval("SELECT CAST(CAST($1::numeric AS money) AS numeric)", value)
            assert bound == native and (value is None or str(bound) == str(native)), value
        for value in out_of_range:
            with pytest.raises(asyncpg.DataError):
                await conn.fetchval("SELECT CAST(CAST($1::numeric AS money) AS numeric)", value)
            with pytest.raises(asyncpg.DataError):
                await conn.fetchval("SELECT CAST($1::money AS numeric)", value)
    finally:
        await conn.close()
