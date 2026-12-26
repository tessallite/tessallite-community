"""Bug-9059: GROUP BY on an output alias is resolved as PostgreSQL resolves it.

A GROUP BY name that is a column of the model groups by that column, even
when a SELECT expression has the same name. Otherwise a name given to a
SELECT expression groups by that expression (the same as its position).
HAVING keeps PostgreSQL's rule: an output alias is not visible there.
Tier: T1.
"""
from __future__ import annotations

import pytest

from period_members_fixture import compile_source_sql

pytestmark = pytest.mark.asyncio


async def _bound(sql: str):
    _sql, bound, _db = await compile_source_sql(sql, "sch", with_bound=True)
    return bound.logical_query


async def test_an_output_alias_groups_by_its_expression():
    lq = await _bound("SELECT UPPER(region) AS r, SUM(sales) AS s FROM shop GROUP BY r")
    assert lq.raw_query.rstrip().endswith("GROUP BY 1")
    assert lq.has_function_grain


async def test_a_model_column_wins_over_an_output_alias_of_the_same_name():
    lq = await _bound(
        "SELECT LOWER(region) AS region, SUM(sales) AS s FROM shop GROUP BY region"
    )
    assert lq.raw_query.rstrip().endswith("GROUP BY region")
    assert lq.grain == ["region"]
