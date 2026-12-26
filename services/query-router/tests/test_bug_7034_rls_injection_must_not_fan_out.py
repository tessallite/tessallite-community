"""Bug-7034 guard: the RLS predicate must never fan out across every scan.

Bug-7034 reports a REAL defect: when two joined relations both expose the
security dimension column, the injected bare predicate ``region_code = 'NORTH'``
is ambiguous and the database rejects the query.

The proposed fix (integration source range ``9ad644b3..review/frozen-
workstream-2-2026-08-10``) made ``_inject_security_where`` collect one injection
target per PHYSICAL SCAN and alias-qualify the predicate with each scan's alias.
That fix was REJECTED during integration because it is a strictly worse defect:

``sqlglot``'s ``scope.tables`` enumerates EVERY relation in the query, and
nothing in ``CompiledPredicate`` records which relation owns the security
column. So for the ordinary star-schema shape the fan-out emits

    WHERE f."region_code" = 'NORTH' AND d."region_code" = 'NORTH'

against ``FROM sales f JOIN dim_product d``. ``dim_product`` has no
``region_code`` column, so the query fails at the source -- row-level security
becomes unusable on EVERY joined model, not just the ambiguous ones. Where the
second relation does carry the column, the extra conjunct silently over-filters
and under-reports.

These tests pin the invariant the rejected fix violated. They are expected to
FAIL against the per-scan fan-out implementation and to PASS against the
current one. A correct Bug-7034 fix must PROVE which relation owns the security
column (the model knows this; ``_inject_security_where`` does not) and qualify
only that relation -- at which point these tests must be updated to assert
single-relation qualification rather than removed.
"""
from __future__ import annotations

import uuid

import pytest
import sqlglot
from sqlglot import exp

from shared.connector_qualify import quote_identifier, quote_table_ref
from src.routing.router import _inject_security_where
from src.security import CompiledPredicate


_PRED = CompiledPredicate(
    sql_expression="\"region_code\" = 'NORTH'",
    active_rule_ids=("r1",),
    security_dimension_columns=("region_code",),
)


def _security_conjunct_count(out_sql: str) -> int:
    """How many times the injected security comparison appears in the output."""
    ast = sqlglot.parse_one(out_sql, read="postgres")
    return sum(
        1
        for eq in ast.find_all(exp.EQ)
        if isinstance(eq.this, exp.Column)
        and eq.this.name == "region_code"
        and "NORTH" in eq.sql(dialect="postgres")
    )


def test_star_schema_join_gets_exactly_one_security_conjunct():
    """The canonical shape: a fact joined to a dimension that does NOT carry
    the security column.

    One conjunct is correct. Two means the predicate was fanned out onto
    ``dim_product``, which has no ``region_code`` -- the source rejects the
    query and row-security is unusable on every joined model.
    """
    sql = (
        "SELECT d.category, SUM(f.amount) "
        "FROM demo.sales AS f "
        "JOIN demo.dim_product AS d ON f.product_id = d.id "
        "GROUP BY d.category"
    )
    out = _inject_security_where(sql, _PRED)

    assert _security_conjunct_count(out) == 1, (
        "the security predicate was injected once per physical scan. "
        "dim_product has no region_code column, so this SQL cannot execute "
        f"and row-security is broken for every joined model. Got: {out}"
    )


def test_three_relation_join_gets_exactly_one_security_conjunct():
    """Fan-out scales with the join width -- a snowflake would emit one bogus
    conjunct per dimension. Pin the count at one regardless of join width."""
    sql = (
        "SELECT d.category, c.name, SUM(f.amount) "
        "FROM demo.sales AS f "
        "JOIN demo.dim_product AS d ON f.product_id = d.id "
        "JOIN demo.dim_customer AS c ON f.cust_id = c.id "
        "GROUP BY d.category, c.name"
    )
    out = _inject_security_where(sql, _PRED)

    assert _security_conjunct_count(out) == 1, (
        f"expected exactly one security conjunct regardless of join width, "
        f"got {_security_conjunct_count(out)} in: {out}"
    )


def test_no_security_conjunct_references_a_relation_that_cannot_carry_it():
    """The safety property behind the count: the injected predicate must never
    name a relation alias that the compiler never claimed owns the column.

    ``CompiledPredicate`` carries column NAMES only, with no relation binding,
    so any alias qualification invented inside ``_inject_security_where`` is a
    guess. Assert that no such guess is made against the dimension aliases.
    """
    sql = (
        "SELECT d.category, SUM(f.amount) "
        "FROM demo.sales AS f "
        "JOIN demo.dim_product AS d ON f.product_id = d.id "
        "GROUP BY d.category"
    )
    out = _inject_security_where(sql, _PRED)
    ast = sqlglot.parse_one(out, read="postgres")

    offending = [
        col.sql(dialect="postgres")
        for col in ast.find_all(exp.Column)
        if col.name == "region_code" and col.table == "d"
    ]
    assert not offending, (
        "the injected predicate qualified the security column with the "
        "dimension alias 'd'. Nothing proved dim_product carries "
        f"region_code. Offending nodes: {offending}"
    )


def test_single_relation_query_is_unaffected():
    """The single-scan case has no ambiguity and must keep working exactly as
    before -- one conjunct, predicate present."""
    out = _inject_security_where("SELECT region_code FROM demo.sales", _PRED)
    assert _security_conjunct_count(out) == 1
    assert "'NORTH'" in out


@pytest.mark.parametrize(
    ("connector", "dialect"),
    [
        ("snowflake", "snowflake"),
        ("postgresql", "postgres"),
        ("redshift", "redshift"),
        ("bigquery", "bigquery"),
    ],
)
@pytest.mark.parametrize(
    ("case", "customer_alias", "quoted", "has_alias"),
    [
        ("quoted_lowercase", "customers", True, True),
        ("unquoted_lowercase", "customers", False, True),
        ("unquoted_uppercase", "CUSTOMERS", False, True),
        ("quoted_mixedcase", "Customers", True, True),
        ("unaliased_table", "customers", False, False),
    ],
)
def test_owner_predicate_keeps_declared_source_identifier(
    connector, dialect, case, customer_alias, quoted, has_alias,
):
    """RLS must use the owner's declared identifier for every supported source."""
    def q(name):
        return quote_identifier(connector, name)

    namespace = "compat_seed_v2"
    customer_ref = q(customer_alias) if quoted else customer_alias
    customer_table = (
        quote_table_ref(connector, namespace + ".customers")
        if has_alias else namespace + "." + customer_alias
    )
    customer_declaration = f"{customer_table} AS {customer_ref}" if has_alias else customer_table
    sql = (
        f"SELECT COUNT(*) AS {q('orders')}, SUM({q('orders')}.{q('sales_amount')}) AS {q('sales')} "
        f"FROM {quote_table_ref(connector, namespace + '.orders')} AS {q('orders')} "
        f"JOIN {customer_declaration} "
        f"ON {q('orders')}.{q('customer_id')} = {customer_ref}.{q('customer_id')}"
    )
    pred = CompiledPredicate(
        sql_expression=f"{q('org_key')} = 'alpha'",
        active_rule_ids=("r1",),
        security_dimension_columns=("org_key",),
        security_column_owners=(("org_key", namespace + ".customers"),),
        compile_connector=connector,
    )

    source = sqlglot.parse_one(sql, read=dialect)
    source_owner_table = source.args["joins"][0].this
    source_declaration = source_owner_table.args["alias"].this if has_alias else source_owner_table.this
    rendered = _inject_security_where(sql, pred, dialect=dialect)
    output = sqlglot.parse_one(rendered, read=dialect)
    owner_table = output.args["joins"][0].this
    declaration = owner_table.args["alias"].this if has_alias else owner_table.this
    injected = [
        eq.this for eq in output.args["where"].find_all(exp.EQ)
        if isinstance(eq.this, exp.Column) and eq.this.name == "org_key"
    ]

    assert len(injected) == 1, (case, rendered)
    qualifier = injected[0].args["table"]
    assert isinstance(source_declaration, exp.Identifier)
    assert isinstance(declaration, exp.Identifier)
    assert isinstance(qualifier, exp.Identifier)
    expected = (source_declaration.this, source_declaration.args.get("quoted"))
    assert (declaration.this, declaration.args.get("quoted")) == expected, (case, rendered)
    assert (qualifier.this, qualifier.args.get("quoted")) == expected, (case, rendered)
    assert qualifier.sql(dialect=dialect) == declaration.sql(dialect=dialect), (case, rendered)
    assert f"{declaration.sql(dialect=dialect)}.{q('org_key')}" in rendered


# ---------------------------------------------------------------------------
# Bug-8896 (formerly Bug-7034) — the underlying defect is STILL OPEN
# ---------------------------------------------------------------------------


def test_bug_8896_self_join_constrains_every_scan_of_the_owner():
    """F-007-05 / Bug-8896 / Bug-9264: a self-join of the owner relation must
    constrain EVERY scan, not just the first. The prior fix qualified only the
    first alias (``e1``), leaving the ``e2`` scan row-UNSECURED — a data leak.
    The predicate must now be AND-combined once per alias (``e1`` AND ``e2``),
    each fully qualified, and still never fan onto a relation that does not own
    the column (Bug-7034 guard stays green). This asserts the both-scans outcome
    and FAILS against the pre-fix first-alias-only code (which emitted 1 conjunct
    bound to ``e1`` only).
    """
    pred = CompiledPredicate(
        sql_expression="\"region_code\" = 'NORTH'",
        active_rule_ids=("r1",),
        security_dimension_columns=("region_code",),
        security_column_owners=(("region_code", "employees"),),
    )
    sql = (
        "SELECT e1.region_code, e2.region_code AS peer_region "
        "FROM employees AS e1 JOIN employees AS e2 ON e1.mgr_id = e2.id"
    )
    out = _inject_security_where(sql, pred)
    ast = sqlglot.parse_one(out, read="postgres")

    injected = [
        eq for eq in ast.find_all(exp.EQ)
        if isinstance(eq.this, exp.Column)
        and eq.this.name == "region_code"
        and "NORTH" in eq.sql(dialect="postgres")
    ]
    assert injected, "the security predicate was not injected at all"
    assert all(col.this.table != "" for col in injected), (
        "the injected security column is unqualified while two scans in scope "
        "both expose it — the database cannot disambiguate it (Bug-8896)"
    )
    # Both owner scans must be constrained — one conjunct qualified to each of
    # the two self-join aliases. The pre-fix code produced exactly one (``e1``).
    qualifying_aliases = {col.this.table for col in injected}
    assert qualifying_aliases == {"e1", "e2"}, (
        "every scan of the owner relation must be constrained; got "
        f"{sorted(qualifying_aliases)} (e2 left row-unsecured is the Bug-8896 leak)"
    )
    assert _security_conjunct_count(out) == 2


def test_f007_05_star_join_with_owners_qualifies_fact_not_dimension():
    """F-007-05: owners pointing at the fact table must qualify ``f``, never
    ``d``, and still emit exactly one conjunct.
    """
    pred = CompiledPredicate(
        sql_expression="\"region_code\" = 'NORTH'",
        active_rule_ids=("r1",),
        security_dimension_columns=("region_code",),
        security_column_owners=(("region_code", "sales"),),
    )
    sql = (
        "SELECT d.category, SUM(f.amount) "
        "FROM demo.sales AS f "
        "JOIN demo.dim_product AS d ON f.product_id = d.id "
        "GROUP BY d.category"
    )
    out = _inject_security_where(sql, pred)
    assert _security_conjunct_count(out) == 1
    ast = sqlglot.parse_one(out, read="postgres")
    offending = [
        col.sql(dialect="postgres")
        for col in ast.find_all(exp.Column)
        if col.name == "region_code" and col.table == "d"
    ]
    assert not offending, (
        "owners named sales, but the predicate was qualified with "
        f"dimension alias d: {offending}"
    )
    fact_qualified = [
        col for col in ast.find_all(exp.Column)
        if col.name == "region_code" and col.table == "f"
    ]
    assert fact_qualified, f"expected f.region_code qualification, got: {out}"


@pytest.mark.asyncio
async def test_rule_owner_is_its_dimension_never_a_same_named_column():
    """Bug-9264, Bug-14052: the owner lookup without a fact-group scope binds
    the rule's dimension to its own source table by ID, whatever order the
    rows arrive in. Another table's column of the same name belongs to a
    different dimension and is never an owner candidate.
    """
    from unittest.mock import AsyncMock

    from shared.security.predicate_compiler import _load_security_column_owners

    fact_table_id = uuid.uuid4()
    rows = [
        ("region_code", "public.dim_region", "dim_region", uuid.uuid4(), "text"),
        ("region_code", "public.sales", "region", fact_table_id, "text"),
    ]

    class _Result:
        def all(self):
            return list(rows)

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Result())
    bindings: dict = {}
    owners = await _load_security_column_owners(
        db, uuid.uuid4(), ["region"], dim_paths=["region"], column_bindings=bindings,
    )
    assert owners == (("region", "public.sales", str(fact_table_id)),)
    assert bindings == {"region": ("region_code", "public.sales", "text")}


def test_every_scanned_owner_named_by_the_policy_is_constrained():
    """Bug-9373: when the owner list names two relations that carry the
    security column and BOTH are scanned, BOTH scans are constrained -- one
    conjunct qualified to ``f`` AND one to ``d``. Taking only the first
    present owner left the ``dim_region`` scan row-unsecured. This is not the
    Bug-7034 fan-out: the predicate is bound only to relations the owner list
    names (``dim_product`` in the star test above still gets none).
    """
    owners = (
        ("region_code", "public.sales", str(uuid.uuid4())),
        ("region_code", "public.dim_region", str(uuid.uuid4())),
    )

    pred = CompiledPredicate(
        sql_expression="\"region_code\" = 'NORTH'",
        active_rule_ids=("r1",),
        security_dimension_columns=("region_code",),
        security_column_owners=owners,
    )
    sql = (
        "SELECT d.category, SUM(f.amount) "
        "FROM public.sales AS f "
        "JOIN public.dim_region AS d ON f.region_id = d.id "
        "GROUP BY d.category"
    )
    out = _inject_security_where(sql, pred)
    assert _security_conjunct_count(out) == 2, (
        "Bug-9373: both owning scans (sales f, dim_region d) must be "
        "constrained, one conjunct each. Got: " + out
    )
    ast = sqlglot.parse_one(out, read="postgres")
    where = ast.args.get("where")
    assert where is not None, f"expected a WHERE clause, got: {out}"
    qualifying_aliases = {
        col.table for col in where.find_all(exp.Column)
        if col.name == "region_code"
    }
    assert qualifying_aliases == {"f", "d"}, (
        "every owning scan must be constrained; got "
        f"{sorted(qualifying_aliases)} in: {out}"
    )
