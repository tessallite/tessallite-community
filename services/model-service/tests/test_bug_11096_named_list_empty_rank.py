"""Bug-11096: a Top N / Bottom N named list ranks an empty value as Analysis Services does.

Excel and other MDX clients read named lists. Analysis Services ranks an empty
value as zero. SQL's default puts NULL first in a descending sort, so "top
year by prior-year revenue" listed the first year (no prior year) first.

Test escape: named-list tests ranked measures that are never empty.
Guard: the list's refresh statement (the one the preview shares) carries the
placement. The sort names the aggregate, not its alias: on a model with fact
groups the router refuses a sort expression over an output alias (found in
real Excel, 2026-10-14). Tier: T1.
"""
from __future__ import annotations

import sqlite3
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from src.api.named_sets import _build_refresh_sql

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(("direction", "expected"), [
    ("top", ["Peak", "Alpha", "Beta"]),
    ("bottom", ["Low", "Alpha", "Beta"]),
])
async def test_rank_ties_use_member_order_with_empty_measures_at_zero(direction, expected):
    """Bug-11096 and Bug-14732: empty measures rank as zero and cutoffs break ties by member."""
    with patch("src.api.named_sets._resolve_dim_name", new=AsyncMock(return_value="region")), \
            patch("src.api.named_sets._resolve_measures",
                  new=AsyncMock(return_value={"value": 'SUM("value")'})):
        sql = await _build_refresh_sql(
            {"type": "topN", "entity": "region", "measure": "value",
             "count": 3, "direction": direction},
            uuid.uuid4(), "shop", AsyncMock(),
        )
    with sqlite3.connect(":memory:") as source:
        source.execute("CREATE TABLE shop (region TEXT, value NUMERIC)")
        source.executemany(
            "INSERT INTO shop VALUES (?, ?)",
            [("Peak", 9), ("Low", -9), ("Zulu", 0), ("Beta", None), ("Alpha", 0)],
        )
        # An explicit secondary order also fixes the answer when the source's
        # available group scan visits equal-ranking members in reverse order.
        source.execute("CREATE INDEX shop_region ON shop (region DESC)")
        assert [region for region, in source.execute(sql)] == expected
