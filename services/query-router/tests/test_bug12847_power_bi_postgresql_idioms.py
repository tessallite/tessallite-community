"""Power BI's PostgreSQL connector data queries over a model (Bug-12847).

Idioms as Cube's cubesql tests record them (compile/mod.rs, test_bi_workarounds.rs),
written over this suite's model and checked against hand totals: UK 18, FR 7.
"""
from __future__ import annotations

import re

import pytest

from src.rewrite.source_sql import rewrite_for_source
from test_bug_10286_passthrough_over_model_relation import _golden_model_slug, _model, _run

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
_ROWS = '(select "country_name", "region", "amount" from {m} "$Table")'


async def _rewrite(template: str) -> str:
    bq, db = _model("", has_complex_sql=True)
    bq.logical_query.raw_query = template.format(rows=_ROWS.format(m=_golden_model_slug(bq)))
    return await rewrite_for_source(bq, db, target_dialect="postgres")


@pytest.mark.parametrize("template, expected", [
    # distinct count with its blank member
    ('select count(distinct "r"."country_name") + max(case when "r"."country_name" is null then 1 else 0 end) '
     'from {rows} "r"', [(2,)]),
    # text contains
    ('select sum("_"."amount") from {rows} "_" where strpos((case when "_"."country_name" is not null '
     "then \"_\".\"country_name\" else '' end), 'U') > 0", [(18.0,)]),
    # is not blank
    ('select sum("_"."amount") from {rows} "_" where not "_"."region" is null and not "_"."region" = \'\' '
     'or not (not "_"."region" is null)', [(25.0,)]),
    # Top N as an IN subquery
    ('select "_"."country_name", sum("_"."amount") from {rows} "_" where "_"."country_name" in '
     '(select "r"."country_name" from {rows} "r" group by "country_name" order by sum("r"."amount") desc limit 1) '
     'group by "_"."country_name"', [("UK", 18.0)]),
])
async def test_power_bi_idiom_answers(template, expected):
    assert sorted(_run(await _rewrite(template))) == expected


async def test_text_projection_cut_to_4000_characters():
    sql = await _rewrite('select left(cast("_"."country_name" as varchar), 4000), sum("_"."amount") '
                         'from {rows} "_" group by 1')
    assert "LEFT(CAST(" in sql.upper()
    # SQLite has no LEFT(); SUBSTR(x, 1, n) is the same cut.
    assert sorted(_run(re.sub(r"(?i)LEFT\((.*?), 4000\)", r"SUBSTR(\1, 1, 4000)", sql))) == [("FR", 7.0), ("UK", 18.0)]
