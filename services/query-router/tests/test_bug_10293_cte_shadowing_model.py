"""Bug-10293: a CTE named like the model is the CTE, not the model.

``WITH modely AS (SELECT ... FROM modely WHERE ...) SELECT COUNT(*) FROM modely``
returned the whole-model count: both passthrough substitutions (the model
relation and the anchor-table swap) replaced every table named like the model,
including the outer reference that binds to the filtered CTE.

Test escape: passthrough tests only used CTE names that differ from the model.
Guard: the rewritten SQL runs on SQLite and the count equals the filtered count,
for a joined dimension (model relation) and an anchor column (anchor swap).
Tier: T3 (wrong numbers on the passthrough route).
"""
from __future__ import annotations

import pytest
import sqlglot

from src.rewrite.model_scope import model_table_ids
from src.rewrite.source_sql import rewrite_for_source
from test_bug_10286_passthrough_over_model_relation import _FACT, _COUNTRY, _model, _run

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_cte_shadowing_model_over_joined_dimension_keeps_the_cte_filter():
    bq, db = _model("", has_complex_sql=True)
    slug = bq.model.slug
    bq.logical_query.raw_query = (
        f"WITH {slug} AS (SELECT country_name FROM {slug} WHERE country_name = 'UK') "
        f"SELECT COUNT(*) AS n FROM {slug}"
    )
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    uk_ids = {cid for cid, name in _COUNTRY if name == "UK"}
    assert _run(sql) == [(sum(1 for cid, *_ in _FACT if cid in uk_ids),)]


@pytest.mark.asyncio
async def test_cte_shadowing_model_over_anchor_column_keeps_the_cte_filter():
    bq, db = _model("", has_complex_sql=True)
    slug = bq.model.slug
    bq.logical_query.raw_query = (
        f"WITH {slug} AS (SELECT region FROM {slug} WHERE region = 'r1') "
        f"SELECT COUNT(*) AS n FROM {slug}"
    )
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")
    assert _run(sql) == [(sum(1 for *_, region in _FACT if region == "r1"),)]


def test_model_table_ids_binds_by_scope():
    tree = sqlglot.parse_one(
        "WITH m AS (SELECT a FROM m WHERE a > 1) "
        "SELECT * FROM m JOIN (SELECT a FROM m) d ON TRUE "
        "WHERE a IN (SELECT a FROM m)",
        read="postgres",
    )
    tables = [t for t in tree.find_all(sqlglot.exp.Table) if t.name == "m"]
    ids = model_table_ids(tree, {"m"})
    # The CTE is visible in every subquery of the statement, so only the
    # reference inside the CTE body binds to the model.
    assert len(tables) == 4
    assert sum(id(t) in ids for t in tables) == 1
    cte_body = tree.find(sqlglot.exp.CTE).this.find(sqlglot.exp.Table)
    assert id(cte_body) in ids

    plain = sqlglot.parse_one(
        "SELECT * FROM m JOIN (SELECT a FROM m) d ON TRUE "
        "WHERE a IN (SELECT a FROM m)",
        read="postgres",
    )
    plain_ids = model_table_ids(plain, {"m"})
    assert all(id(t) in plain_ids for t in plain.find_all(sqlglot.exp.Table))

    qualified = sqlglot.parse_one("SELECT * FROM public.m", read="postgres")
    qualified_table = qualified.find(sqlglot.exp.Table)
    assert model_table_ids(qualified, {"m"}) == {id(qualified_table)}
    assert model_table_ids(qualified, {("public", "m")}) == {id(qualified_table)}
    assert model_table_ids(qualified, {("other", "m")}) == set()
