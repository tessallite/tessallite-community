"""Bug-10324 [RLS bypass] — owner qualification must stay out of the mapping subquery.

A user-mapping rule compiles to ``region IN (SELECT region FROM map WHERE
user_id = 'ana')``. When the mapping table's value column shares the secured
column's name, qualifying every column of the predicate also qualified the
subquery's ``region`` with the fact alias. The subquery then returned the outer
row's own region, so the rule was true for every row.

Test escape: owner-binding tests used role predicates only, never a predicate
with its own subquery. Guard: this file plus the real-PostgreSQL
``test_user_mapping_rls_keeps_the_mapping_subquery_uncorrelated``. Tier: T3.
"""
from __future__ import annotations

import sqlglot
from sqlglot import exp

from src.routing.router import _inject_security_where
from src.security import CompiledPredicate


def test_mapping_subquery_column_is_not_qualified_with_the_outer_alias():
    compiled = CompiledPredicate(
        sql_expression=(
            '"region" IN (SELECT "region" FROM "acme"."user_region_map" '
            "WHERE \"user_id\" = 'ana')"
        ),
        active_rule_ids=("r1",),
        security_dimension_columns=("region",),
        security_column_owners=(("region", "sales_fact"),),
    )
    out = _inject_security_where(
        "SELECT f.region, SUM(f.amount) FROM acme.sales_fact AS f GROUP BY f.region",
        compiled,
    )
    ast = sqlglot.parse_one(out, read="postgres")
    [membership] = list(ast.find_all(exp.In))
    # The outer column is bound to the owning scan ...
    assert membership.this.table == "f"
    # ... and the subquery keeps its own, unqualified mapping column.
    inner = membership.args["query"].this
    assert [c.sql() for c in inner.expressions] == ['"region"']
    assert all(not col.table for col in inner.find_all(exp.Column))
