"""Router-level integration tests for row security.

Invariants under test:
  * A principal with a matching active rule has the security predicate
    injected per-scan via ``_inject_security_where`` — AND'd into the WHERE
    clause of every SELECT that reads a physical table, not wrapped in an
    outer subquery.
  * The fixtures here route to ``route_type="source"`` because no RLS-SAFE
    accelerated candidate exists in them, NOT because an active rule
    disables acceleration. Bug-7033 / Bug-8018 removed that rule: an
    aggregate whose grain carries every security column, or a pocket whose
    ``row_manifest`` proves it materialised them, IS served under active
    row security with the same predicate injected. Those paths are covered
    by ``test_bug_8018_rls_pocket_serving.py`` and the RLS-safe aggregate
    tests; do not read a ``route_type == "source"`` assertion in this file
    as evidence that the fast paths are switched off.
  * A principal with no matching rule takes the normal routing path
    (aggregate or source) unchanged.
  * Passing ``principal=None`` is fully backwards-compatible with the
    pre-Phase-5 router — existing call sites that omit the argument see
    no behavior change.
  * Multiple active rules join with ``AND`` in the injected predicate.
  * user_mapping rules emit an IN-subquery against the mapping table.
"""
from __future__ import annotations

import types
import uuid
from functools import partial
from unittest.mock import AsyncMock, patch

import pytest
import sqlglot
from fastapi import HTTPException
from sqlglot import exp

from shared.db.models import ModelColumn, ModelTable
from shared.security.predicate_compiler import _load_security_column_owners
from src.routing.router import route_query, _inject_security_where
from src.security import CompiledPredicate, Principal

from conftest import make_aggregate, make_agg_col, make_dimension, make_measure
from test_query_flow import _bind


_PATCH_LOAD = "src.routing.aggregate_matcher.load_active_aggregates"
_PATCH_COMPILE = "src.routing.router.compile_row_security"
_PATCH_OWNERS = "shared.security.predicate_compiler._load_security_column_owners"

pytestmark = pytest.mark.integration


async def _load_text_security_metadata(db, model_id, columns, dim_paths=None, data_types=None, column_bindings=None, *, owners=()):
    if data_types is not None:
        data_types.update(dict.fromkeys(columns, "text"))
    return owners


@pytest.fixture(autouse=True)
def _synthetic_security_metadata():
    # These pre-resolved source fixtures declare text keys and no source graph.
    with patch(_PATCH_OWNERS, side_effect=_load_text_security_metadata):
        yield


@pytest.mark.parametrize("connector,dialect", [
    ("postgresql", "postgres"), ("bigquery", "bigquery"), ("hadoop_spark", "spark"),
    ("postgresql", "bigquery"), ("postgresql", "spark"), ("postgresql", "redshift"),
    ("postgresql", "snowflake"), ("postgresql", "tsql"),
])
@pytest.mark.parametrize("policy,expected", [
    ("named_grants", [10, 20, 40, 50, 60]),
    ("same_role", [40]),
    ("wildcard", [10, 40, 50]),
    ("user_mapping", [10, 40, 50]),
])
async def test_bound_rule_references_keep_their_owners_across_grant_composition(connector, dialect, policy, expected):
    """Bug-12077: neither denied rows nor lost grants after physical remapping."""
    import sqlite3
    from shared.security.predicate_compiler import compile_row_security

    rules = [
        _role_rule("customer_region", "in('customer_region','A')", ["customer_a"]),
        _role_rule("order_region", "in('order_region','B')", ["order_b"]),
    ]
    if policy == "same_role":
        rules[1].applies_to_roles = ["customer_a"]
    elif policy == "wildcard":
        rules.append(_role_rule("customer_region", "in('customer_region','A')", ["*"]))
    elif policy == "user_mapping":
        rules.append(types.SimpleNamespace(
            id=uuid.uuid4(), name="mapping", dimension_path="customer_region", rule_type="user_mapping",
            mapping_table_id=uuid.uuid4(), mapping_user_column="username", mapping_value_column="region",
            applies_to_roles=[], attribute_source="role", attribute_claim_name=None,
        ))
    db = _db_returning(rules)
    scope = {"group_id": "sales", "groups": {"sales": {"customers", "orders"}}, "dimensions": {
        name: {"families": {owner}, "column_name": "region", "owners": (("region", owner),), "data_type": "text"}
        for name, owner in (("customer_region", "customers"), ("order_region", "orders"))
    }}
    principal = Principal("u", roles=frozenset({"customer_a", "order_b"}))
    with patch("shared.security.predicate_compiler._load_mapping_table", AsyncMock(
        return_value=types.SimpleNamespace(physical_name="allowed", source_id="source"),
    )):
        compiled = await compile_row_security("model", principal, db, connector, model_scope=scope)
    # Qualified references must survive the existing dialect render boundary,
    # then bind only to the aliases of their own source relations.
    query = "SELECT o.amount FROM orders o JOIN customers c ON o.customer_id=c.id ORDER BY o.amount"
    governed = _inject_security_where(query, compiled, dialect=dialect)
    executable = sqlglot.parse_one(governed, read=dialect).sql(dialect="sqlite")
    with sqlite3.connect(":memory:") as source:
        source.executescript(
            "CREATE TABLE customers(id INTEGER,region TEXT);"
            "INSERT INTO customers VALUES(1,'A'),(2,'B'),(3,'C');"
            "CREATE TABLE orders(customer_id INTEGER,region TEXT,amount INTEGER);"
            "INSERT INTO orders VALUES(1,'A',10),(2,'B',20),(2,'A',999),(1,'B',40),(1,'C',50),(3,'B',60);"
            "CREATE TABLE allowed(username TEXT,region TEXT); INSERT INTO allowed VALUES('u','A'),('other','B');"
        )
        assert [row[0] for row in source.execute(executable)] == expected
    if policy != "user_mapping":
        from src.routing.router import _remap_security_columns, _rls_security_col_physical_map
        aggregate = types.SimpleNamespace(grain=["customer_region", "order_region"],
                                         grain_physical_cols=["customer_key", "order_key"])
        mapping = _rls_security_col_physical_map(aggregate, compiled)
        assert mapping == {(('customers',), "region"): "customer_key", (('orders',), "region"): "order_key"}
        remapped = _remap_security_columns(compiled, mapping)
        materialized_sql = _inject_security_where("SELECT amount FROM agg ORDER BY amount", remapped, dialect=dialect)
        executable = sqlglot.parse_one(materialized_sql, read=dialect).sql(dialect="sqlite")
        with sqlite3.connect(":memory:") as source:
            source.executescript(
                "CREATE TABLE agg(customer_key TEXT,order_key TEXT,amount INTEGER);"
                "INSERT INTO agg VALUES('A','A',10),('B','B',20),('B','A',999),('A','B',40),('A','C',50),('C','B',60);"
            )
            assert [row[0] for row in source.execute(executable)] == expected


def test_bound_owner_cannot_fall_back_to_an_unrelated_same_named_source_column():
    """Bug-12077: a missing owner is a refusal, never a name-based grant."""
    compiled = CompiledPredicate(
        sql_expression='"customers"."region" = \'A\'', active_rule_ids=("r",),
        security_dimension_columns=("region",),
        security_column_owners=(("customer_region", "customers"),),
        security_dimension_bindings=(("customer_region", "region", "customers"),),
    )
    with pytest.raises(HTTPException) as refused:
        _inject_security_where("SELECT region FROM orders", compiled)
    assert refused.value.detail["reason_code"] == "security_column_owner_not_scanned"
    from src.routing.router import _remap_security_columns, _without_security_owners
    from src.security import RowSecurityCompileError
    with pytest.raises(RowSecurityCompileError):
        _remap_security_columns(compiled, {("orders", "region"): "region"})
    multiple = types.SimpleNamespace(**compiled.__dict__)
    multiple.security_dimension_bindings += (("order_region", "region", "orders"),)
    with pytest.raises(RowSecurityCompileError):
        _without_security_owners(multiple)


def test_bigquery_dotted_owner_remaps_to_aggregate_and_pocket_outputs():
    from src.routing.router import (
        _inject_security_where, _pocket_security_output_map,
        _remap_security_columns, _rls_security_col_physical_map,
    )

    compiled = CompiledPredicate(
        sql_expression="`dataset.sales`.`region` = 'NORTH'",
        active_rule_ids=("rule",),
        security_dimension_columns=("region",),
        security_dimension_bindings=(("region", "region", "dataset.sales"),),
        compile_connector="bigquery",
    )
    aggregate = types.SimpleNamespace(grain=["region"], grain_physical_cols=["stored_region"])
    aggregate_map = _rls_security_col_physical_map(aggregate, compiled)
    remapped = _remap_security_columns(compiled, aggregate_map)
    assert "stored_region" in remapped.sql_expression
    assert "dataset.sales" not in remapped.sql_expression
    aggregate_sql = _inject_security_where(
        "SELECT stored_region FROM agg_table", remapped, dialect="bigquery",
    )
    assert "stored_region" in aggregate_sql
    assert "NORTH" in aggregate_sql

    from test_bug_8018_rls_pocket_serving import _pocket
    pocket = _pocket("SELECT * FROM sales", manifest_cols=("region",))
    pocket_map = _pocket_security_output_map(pocket, compiled)
    assert pocket_map is not None
    pocket_predicate = _remap_security_columns(compiled, pocket_map)
    assert "dataset.sales" not in pocket_predicate.sql_expression
    assert "region" in pocket_predicate.sql_expression
    pocket_sql = _inject_security_where("SELECT region FROM pocket_tbl", pocket_predicate, dialect="bigquery")
    assert "NORTH" in pocket_sql


@pytest.mark.parametrize("privileged", [False, True])
@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize("grain,stored,safe", [
    ("region", "region", False),
    ("customer_region", "customer_region", True),
    ("customer_region", "stored_customer_region", True),
])
async def test_security_dimension_identity_survives_source_and_aggregate_names(
    privileged, forced, grain, stored, safe,
):
    """Bug-12059: a physical spelling never admits another semantic field.

    Compiler, admission, rename and injection are real. SQLite executes the
    resulting source/aggregate SQL against the same independently seeded rows.
    """
    import sqlite3
    from shared.security.predicate_compiler import compile_row_security
    from src.routing.router import NoAggregateMatchError

    rule = _role_rule("customer_region", "in('customer_region', 'A')", ["restricted"])
    roles = {"restricted", "tenant_admin"} if privileged else {"restricted"}
    principal = Principal("u", roles=frozenset(roles))
    db = _db_returning([rule])
    compiled = await compile_row_security("model-1", principal, db, model_scope={
        "group_id": "sales", "groups": {"sales": {"sales"}},
        "dimensions": {"customer_region": {
            "families": {"sales"}, "column_name": "region", "owners": (("region", "sales"),), "data_type": "text",
        }},
    })
    # This file's pre-resolved synthetic BoundQuery has no source catalogue.
    # Use its existing bare-column source contract; the real-PG integration
    # matrix below exercises compiler owners and the physical join planner.
    from dataclasses import replace
    compiled = replace(compiled, security_column_owners=())
    amount = make_measure("amount")
    bound = _bind("SELECT SUM(amount) AS total FROM sales", [amount], [])
    agg = make_aggregate([grain], [make_agg_col(amount)], target_schema="main")
    agg.grain_physical_cols = [stored]
    with patch(_PATCH_LOAD, AsyncMock(return_value=[agg])):
        if forced and not safe:
            with pytest.raises(NoAggregateMatchError):
                await route_query(bound, db, row_security=compiled, force_route="aggregate")
            return
        decision = await route_query(
            bound, db, row_security=compiled, force_route="aggregate" if forced else None,
        )
    assert decision.route_type == ("aggregate" if safe else "source")
    with sqlite3.connect(":memory:") as source:
        source.executescript("CREATE TABLE sales(region TEXT, sales_region TEXT, amount INTEGER);"
                             "INSERT INTO sales VALUES ('A','B',10),('B','A',999);")
        backing = "region" if safe else "sales_region"
        source.execute(f'CREATE TABLE agg_table AS SELECT {backing} AS "{stored}", '
                       f'SUM(amount) AS amount__sum FROM sales GROUP BY {backing}')
        assert source.execute(decision.rewritten_query).fetchall() == [(10,)]


@pytest.mark.parametrize("grain,physical", [
    (["region"], ["region"]),
    (["customer_region"], []),
    (["customer_region"], [""]),
    (["customer_region", "another_region"], ["one", "two"]),
])
def test_security_grain_mapping_refuses_missing_malformed_or_ambiguous_bindings(grain, physical):
    """Bug-12059: eligibility and injection cannot disagree on a binding."""
    from src.routing.router import _aggregate_is_rls_safe, _rls_security_col_physical_map
    compiled = CompiledPredicate(
        sql_expression="region = 'A'", active_rule_ids=("rule",),
        security_dimension_columns=("region",),
        security_dimension_bindings=(("customer_region", "region", ""), ("another_region", "region", "")),
    )
    aggregate = types.SimpleNamespace(grain=grain, grain_physical_cols=physical)
    assert not _aggregate_is_rls_safe(aggregate, compiled)
    assert _rls_security_col_physical_map(aggregate, compiled) == {}


@pytest.mark.parametrize("force_route", [None, "aggregate"])
async def test_security_predicate_remapping_allows_overlapping_source_and_output_names(force_route):
    """Bug-12066: map simultaneously when an output is another input."""
    import sqlite3
    from shared.security.predicate_compiler import compile_row_security
    rules = [
        _role_rule("customer_region", "in('customer_region', 'A')", ["restricted"]),
        _role_rule("region", "in('region', 'B')", ["restricted"]),
    ]
    db = _db_returning(rules)
    compiled = await compile_row_security("model-1", Principal("u", roles=frozenset({"restricted"})), db,
        model_scope={"group_id": "sales", "groups": {"sales": {"sales"}}, "dimensions": {
            name: {"families": {"sales"}, "column_name": physical, "owners": ((physical, "sales"),), "data_type": "text"}
            for name, physical in (("customer_region", "region"), ("region", "sales_region"))
        }})
    from dataclasses import replace
    compiled = replace(compiled, security_column_owners=())  # synthetic BoundQuery has no source catalogue
    amount = make_measure("amount")
    bound = _bind("SELECT SUM(amount) AS total FROM sales", [amount], [])
    aggregate = make_aggregate(["customer_region", "region"], [make_agg_col(amount)], target_schema="main")
    aggregate.grain_physical_cols = ["customer_region", "region"]
    with patch(_PATCH_LOAD, AsyncMock(return_value=[aggregate])):
        decision = await route_query(bound, db, row_security=compiled, force_route=force_route)
    assert decision.route_type == "aggregate"
    with sqlite3.connect(":memory:") as source:
        source.executescript("CREATE TABLE agg_table(customer_region TEXT, region TEXT, amount__sum INTEGER);"
                             "INSERT INTO agg_table VALUES ('A','B',10),('B','A',999);")
        assert source.execute(decision.rewritten_query).fetchall() == [(10,)]


def _role_rule(
    path: str,
    expr: str,
    roles: list[str],
    rule_id=None,
    attribute_source: str = "jwt_role",
    attribute_claim_name: str | None = None,
):
    return types.SimpleNamespace(
        id=rule_id or uuid.uuid4(),
        rule_type="role_predicate",
        name="test-rule",
        dimension_path=path,
        predicate_expression=expr,
        applies_to_roles=roles,
        mapping_table_id=None,
        mapping_user_column=None,
        mapping_value_column=None,
        is_enabled=True,
        attribute_source=attribute_source,
        attribute_claim_name=attribute_claim_name,
    )


def _user_mapping_rule(path: str, table_id, user_col: str, value_col: str, rule_id=None):
    return types.SimpleNamespace(
        id=rule_id or uuid.uuid4(),
        rule_type="user_mapping",
        name="test-mapping-rule",
        dimension_path=path,
        predicate_expression=None,
        applies_to_roles=None,
        mapping_table_id=table_id,
        mapping_user_column=user_col,
        mapping_value_column=value_col,
        is_enabled=True,
    )


def _text_security_columns(rules, table):
    """Owner rows for text dimensions whose name is the path's last segment."""
    table_id = uuid.uuid4()
    return [
        (dimension, table, dimension, table_id, "text")
        for dimension in dict.fromkeys(rule.dimension_path.split(".")[-1] for rule in rules)
    ]


def _db_returning(
    rules, *, security_columns=(), text_dimension_table=None,
    model_tables=(), model_columns=(),
):
    """Fake AsyncSession whose ``execute()`` dispatches by table-name
    substring of the compiled statement — same pattern as the compiler
    unit tests.
    """

    if text_dimension_table:
        security_columns = _text_security_columns(rules, text_dimension_table)

    class _Result:
        def __init__(self, items):
            self._items = list(items)

        def scalars(self):
            items = self._items

            class _S:
                def all(self_inner):
                    return items

            return _S()

        def scalar_one_or_none(self):
            return self._items[0] if self._items else None

        def fetchall(self):
            return []

    db = AsyncMock()
    db.info = {}

    async def _execute(stmt):
        text = str(stmt).lower()
        if "row_security_rules" in text:
            return _Result(rules)
        if security_columns and "model_columns.data_type" in text and "dimensions" in text:
            return types.SimpleNamespace(all=lambda: security_columns)
        if text.startswith("select model_columns."):
            return _Result(model_columns)
        if text.startswith("select model_tables."):
            if "where model_tables.id =" in text:
                table_ids = stmt.compile().params.values()
                return _Result(table for table in model_tables if table.id in table_ids)
            return _Result(model_tables)
        return _Result([])

    async def _scalar(stmt):
        return (await _execute(stmt)).scalar_one_or_none()

    db.execute = _execute
    db.scalar = _scalar

    # Provide a real async context manager for begin_nested() so
    # record_aggregate_miss (invoked when an aggregate is matched then rejected
    # by the percentile gate) does not leave an unawaited coroutine warning.
    class _NestedCtx:
        async def __aenter__(self_inner):
            return self_inner

        async def __aexit__(self_inner, *exc):
            return False

    db.begin_nested = lambda: _NestedCtx()
    return db


def _mapped_sales_query():
    """Bind the sales fields and their row policy to the same source owner."""
    measure = make_measure("revenue")
    dimension = make_dimension("region_code")
    bq = _bind(
        "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code",
        [measure], [dimension],
    )
    # The tables below are the source graph; the synthetic single-table one stands aside.
    bq.model._routing_source_table = None
    source_id = uuid.uuid4()
    sales = ModelTable(
        id=uuid.uuid4(), model_id=bq.model.id, source_id=source_id,
        physical_name="sales", alias="sales", table_type="fact",
    )
    mapping_table = ModelTable(
        id=uuid.uuid4(), model_id=bq.model.id, source_id=source_id,
        physical_name="demo_data.user_region_map", alias="user_region_map", table_type="dim_detail",
    )
    region = ModelColumn(
        id=uuid.uuid4(), model_table_id=sales.id, column_name="region_code", data_type="text",
    )
    revenue = ModelColumn(
        id=uuid.uuid4(), model_table_id=sales.id, column_name="revenue", data_type="integer",
    )
    dimension.source_column_id = region.id
    measure.source_column_id = revenue.id
    rule = _user_mapping_rule("region.region_code", mapping_table.id, "user_id", "region_code")
    principal = Principal(user_identity="alice@x", roles=frozenset())
    db = _db_returning(
        [rule],
        security_columns=[(
            region.column_name, sales.physical_name, dimension.name, sales.id, region.data_type,
        )],
        model_tables=(sales, mapping_table), model_columns=(region, revenue),
    )
    db.get.return_value = None
    return bq, db, principal


# ---------------------------------------------------------------------------
# Core invariant: active rule injects predicate; RLS-safe aggregates served
# ---------------------------------------------------------------------------


async def test_principal_with_matching_rule_serves_rls_safe_aggregate():
    """Bug-7033: when the security dimension column is in the aggregate grain,
    the aggregate IS served with the predicate injected — not bypassed."""
    m = make_measure("revenue")
    d = make_dimension("region_code")
    agg = make_aggregate(["region_code"], [make_agg_col(m)])

    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    principal = Principal(
        user_identity="alice@x", roles=frozenset({"region_manager_north"})
    )
    db = _db_returning([rule])

    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = [agg]
        decision = await route_query(bq, db, principal=principal)

    # Bug-7033: the aggregate is RLS-safe (grain includes region_code), so
    # the route is "aggregate" with the security predicate injected.
    assert decision.route_type == "aggregate"
    assert decision.aggregate_id == str(agg.id)
    assert "\"region_code\" = 'NORTH'" in decision.rewritten_query
    assert "Row security active" in decision.reason
    assert "RLS-safe aggregate" in decision.reason
    # F002/F003: row-security routes transport the same matcher facts.
    assert decision.required_grain == ["region_code"]
    assert decision.grouped_grain == ["region_code"]
    assert decision.required_statistics == [("revenue", "sum")]
    # The aggregate loader IS called now (Bug-7033 fix).
    mock_load.assert_called_once()


async def test_rls_chooses_larger_security_grain_without_changing_unsecured_choice():
    """The best ordinary aggregate must not hide a viable RLS-safe one."""
    import sqlite3

    m = make_measure("revenue")
    org = make_dimension("org_key")
    bound = _bind("SELECT org_key, SUM(revenue) FROM sales GROUP BY org_key", [m], [org])
    small = make_aggregate(
        ["org_key", "country_code"], [make_agg_col(m)], agg_id="small",
        physical_table_name="small_agg", target_schema="main",
    )
    large = make_aggregate(
        ["org_key", "country_code", "order_id"], [make_agg_col(m)], agg_id="large",
        physical_table_name="large_agg", target_schema="main",
    )
    compiled = CompiledPredicate(
        sql_expression='"order_id" = 1', active_rule_ids=("order-rule",),
        security_dimension_columns=("order_id",),
    )
    db = _db_returning([])
    with patch(_PATCH_LOAD, AsyncMock(return_value=[small, large])):
        unsecured = await route_query(bound, db)
        secured = await route_query(bound, db, row_security=compiled)
    with patch(_PATCH_LOAD, AsyncMock(return_value=[small])), patch(
        "src.routing.router.record_aggregate_miss", new_callable=AsyncMock,
    ) as record_miss:
        refused = await route_query(bound, db, row_security=compiled)
    assert unsecured.route_type == "aggregate"
    assert unsecured.aggregate_id == str(small.id)
    assert secured.route_type == "aggregate"
    assert secured.aggregate_id == str(large.id)
    assert '"order_id" = 1' in secured.rewritten_query
    assert refused.route_type == "source"
    assert "Aggregate small is not RLS-safe: row-security column is absent from aggregate grain" in refused.reason
    record_miss.assert_awaited_once_with(small, db)
    assert refused.pending_hit_credit is None
    with sqlite3.connect(":memory:") as source:
        source.executescript("""
            CREATE TABLE sales(org_key TEXT, country_code TEXT, order_id INTEGER, revenue INTEGER);
            INSERT INTO sales VALUES ('A','US',1,10),('A','US',2,90),('B','US',1,20),('B','US',2,80);
            CREATE TABLE small_agg AS SELECT org_key, country_code, SUM(revenue) AS revenue__sum
                FROM sales GROUP BY org_key, country_code;
            CREATE TABLE large_agg AS SELECT org_key, country_code, order_id,
                SUM(revenue) AS revenue__sum FROM sales GROUP BY org_key, country_code, order_id;
        """)
        assert source.execute(unsecured.rewritten_query).fetchall() == [("A", 100), ("B", 100)]
        assert source.execute(secured.rewritten_query).fetchall() == [("A", 10), ("B", 20)]
        assert source.execute(refused.rewritten_query).fetchall() == [("A", 10), ("B", 20)]


@pytest.mark.parametrize("refusal", ["parity", "validation", "validation_private", "rewrite_private", "security_grain"])
async def test_rls_aggregate_refusal_explains_source_route_and_forced_422(refusal):
    """A late refusal of the matched aggregate explains the source route, keeps
    security values out of the text, and records its reason code with and
    without row security."""
    from contextlib import nullcontext
    from src.api.governed_query import _route_prepared_query
    from src.routing.aggregate_matcher import AggregateMatchResult

    measure = make_measure("revenue")
    dimension = make_dimension("region_code")
    aggregate = make_aggregate(["region_code"], [make_agg_col(measure)])
    bound = _bind(
        "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code",
        [measure], [dimension],
    )
    if refusal == "security_grain":
        # Bug-13416: a matching aggregate can omit the unprojected RLS column.
        aggregate = make_aggregate(["other"], [make_agg_col(measure)])
        bound = _bind("SELECT SUM(revenue) FROM sales", [measure], [dimension])
    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    principal = Principal("alice@x", roles=frozenset({"region_manager_north"}))
    db = _db_returning([rule])
    if refusal == "security_grain":
        refusal_patch = nullcontext()
        candidate_patch = patch(
            "src.routing.router.find_best_aggregate",
            new=AsyncMock(return_value=AggregateMatchResult(aggregate=aggregate)),
        )
        expected = f"Aggregate {aggregate.id} is not RLS-safe: row-security column is absent from aggregate grain"
        code = "not_rls_safe"
    elif refusal == "parity":
        candidate_patch = nullcontext()
        reason = "is answered differently by its storing database (measured: text)"
        refusal_patch = patch(
            "src.routing.cross_connection_parity.parity_refusal",
            new=AsyncMock(return_value=reason),
        )
        expected = f"Aggregate {aggregate.id} {reason}"
        code = "connection_behaviour_differs"
    elif refusal.startswith("validation"):
        candidate_patch = nullcontext()
        reason = (
            "security_region PRIVATE_VALUE is unavailable"
            if refusal == "validation_private" else "stored statistic cannot serve this query"
        )
        refusal_patch = patch(
            "src.routing.router.validate_aggregate_route",
            return_value=(False, reason),
        )
        expected = f"Aggregate {aggregate.id} rejected by the exactness check"
        code = "exactness_rejected"
    else:
        candidate_patch = nullcontext()
        from src.rewrite.aggregate import AggregateRewriteUnsupported
        refusal_patch = patch(
            "src.routing.router.rewrite_for_aggregate",
            side_effect=AggregateRewriteUnsupported("security_region PRIVATE_VALUE is unavailable"),
        )
        expected = f"Aggregate {aggregate.id} cannot serve query shape"
        code = "rewrite_unsupported"

    with patch(_PATCH_LOAD, new=AsyncMock(return_value=[aggregate])), refusal_patch, candidate_patch:
        decision = await route_query(bound, db, principal=principal)
        # The same late refusal without row security records the same code.
        unsecured = (
            None if refusal == "security_grain"
            else await route_query(_bind(
                "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code",
                [measure], [dimension],
            ), _db_returning([]))
        )
        with pytest.raises(HTTPException) as exc:
            await _route_prepared_query(
                types.SimpleNamespace(bound=bound, persona=None, compiled_rls=None),
                types.SimpleNamespace(force_route="aggregate", canonical_sql=False),
                db,
                principal=principal,
                user_identity=principal.user_identity,
                tenant_id="test",
            )

    assert decision.route_type == "source"
    assert expected in decision.reason
    # The miss names the refused candidate's own code, not prose.
    assert decision.aggregate_skipped_reasons == [code]
    if unsecured is not None:
        assert unsecured.route_type == "source"
        assert unsecured.aggregate_skipped_reasons == [code]
    assert exc.value.status_code == 422
    assert exc.value.detail["error_type"] == "no_aggregate_match"
    assert expected not in exc.value.detail["message"]
    assert "requested aggregate route" in exc.value.detail["message"]
    assert expected in str(exc.value.__cause__)
    if refusal.endswith("private"):
        for message in (decision.reason, str(exc.value.__cause__)):
            assert "security_region" not in message
            assert "PRIVATE_VALUE" not in message


async def _stored_miss_and_route_trace(decision):
    """The miss reason the API stores and the route trace the query logger
    writes for one routed decision."""
    from src.api.routes import record_query_success
    from src.logging.query_logger import log_query
    from test_bug9127_response_ms import _CaptureDB, _bound as _trace_bound
    from test_miss_log_upsert_bug6726 import _make_bound

    log_miss = AsyncMock()
    with patch("src.logging.query_logger.log_query", AsyncMock()), \
            patch("src.logging.query_logger.log_query_miss", log_miss), \
            patch("shared.audit.logger.audit", AsyncMock()), \
            patch("shared.db.runtime.write_execution_receipt", AsyncMock(return_value=None)):
        await record_query_success(
            AsyncMock(), bound=_make_bound(), decision=decision, elapsed_ms=10,
            rows_returned=1, bytes_processed=10, user_identity="app", tenant_id="tenant",
        )
    trace_db = _CaptureDB()
    await log_query(
        db=trace_db, bound_query=_trace_bound(), decision=decision,
        execution_ms=10, rows_returned=1, bytes_processed=0,
    )
    route = next(r.detail for r in trace_db.added if getattr(r, "route_stage", None) == "route")
    return log_miss.await_args.args[2], route


def _north_rule():
    return _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )


_NORTH_MANAGER = Principal("alice@x", roles=frozenset({"region_manager_north"}))


@pytest.mark.parametrize("secured", [False, True])
@pytest.mark.parametrize("candidates", ["none", "late_refusal"])
async def test_source_miss_keeps_every_refusal_code_and_missing_filter_column(secured, candidates):
    """With and without row security, the stored miss and the route trace name
    the refusal of a candidate that lacks the filter column, the late refusal of
    the matcher's chosen candidate and the filter column, or ``no_aggregate``
    when there was no candidate."""
    from src.ir.logical_query import LogicalFilter

    measure = make_measure("revenue")
    region, country = make_dimension("region_code"), make_dimension("country")
    bound = _bind(
        "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code",
        [measure], [region],
    )
    # The country filter, bound as the binder binds a WHERE clause.
    bound.resolved_filters = [LogicalFilter("country", "eq", "FR")]
    bound.resolved_dimensions_by_name = {"region_code": region, "country": country}
    aggregates = [] if candidates == "none" else [
        make_aggregate(["region_code"], [make_agg_col(measure)], agg_id="without-country"),
        make_aggregate(["region_code", "country"], [make_agg_col(measure)], agg_id="with-country"),
    ]
    with patch(_PATCH_LOAD, new=AsyncMock(return_value=aggregates)), patch(
        "src.routing.cross_connection_parity.parity_refusal",
        new=AsyncMock(return_value="is answered differently by its storing database (measured: text)"),
    ):
        decision = await route_query(
            bound, _db_returning([_north_rule()] if secured else []),
            principal=_NORTH_MANAGER if secured else None,
        )

    codes = (
        ["no_aggregate"] if candidates == "none"
        else ["connection_behaviour_differs", "grain_missing"]
    )
    columns = [] if candidates == "none" else ["country"]
    assert decision.route_type == "source"
    assert decision.reason.startswith("Row security active") is secured
    assert sorted(decision.aggregate_skipped_reasons) == codes
    assert decision.filter_columns_missing == columns
    stored, route = await _stored_miss_and_route_trace(decision)
    assert stored == "aggregate_skip:" + ",".join(codes)
    assert sorted(route["aggregate_skipped_reasons"]) == codes
    assert route.get("filter_columns_missing", []) == columns


@pytest.mark.parametrize("secured", [False, True])
@pytest.mark.parametrize("artifact", ["aggregate", "pocket"])
async def test_execution_fallback_keeps_the_matchers_refusals_and_missing_filter_column(secured, artifact):
    """An aggregate or pocket admitted after another candidate lacked the filter
    column, and then refreshed before it was read, falls back to the source. The
    stored miss and the route trace keep the matcher's codes and the missing
    column beside the fallback's own code, with and without row security. The
    admitted route itself reports no miss."""
    import src.rewrite.query_rewriter as qr_query_rewriter
    import src.api.query_success_log as qr_query_success_log
    import src.api.routed_execution as qr_routed_execution

    from contextlib import asynccontextmanager

    from shared.miss_reason_taxonomy import BUILD, classify_reason
    from src.api import routes
    from src.ir.logical_query import LogicalFilter, PocketMatchResult
    from src.routing.artifact_generation_guard import ArtifactGenerationChangedError
    from test_bug_8018_rls_pocket_serving import _pocket
    from test_route_missing_target import _bound as _execution_bound

    measure = make_measure("revenue")
    region, country = make_dimension("region_code"), make_dimension("country")
    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bound = _bind(sql, [measure], [region])
    bound.resolved_filters = [LogicalFilter("country", "eq", "FR")]
    bound.resolved_dimensions_by_name = {"region_code": region, "country": country}
    aggregates = [
        make_aggregate(["region_code"], [make_agg_col(measure)], agg_id="without-country"),
        make_aggregate(["region_code", "country"], [make_agg_col(measure)], agg_id="with-country"),
    ]

    async def parity(_query, _artifact, _db, *, artifact_kind="aggregate", **_kwargs):
        # For the pocket case the covering aggregate is refused late, so the
        # pocket is admitted after the matcher ran.
        if artifact == "pocket" and artifact_kind == "aggregate":
            return "is answered differently by its storing database (measured: text)"
        return None

    pocket = _pocket("SELECT * FROM sales")
    with patch(_PATCH_LOAD, new=AsyncMock(return_value=aggregates)), patch(
        "src.routing.cross_connection_parity.parity_refusal", new=parity,
    ), patch(
        "src.routing.router.find_best_pocket",
        new=AsyncMock(return_value=PocketMatchResult(pocket=pocket if artifact == "pocket" else None)),
    ), patch(
        "src.routing.router.rewrite_for_pocket",
        return_value="SELECT region_code, SUM(revenue) FROM pocket_tbl GROUP BY region_code",
    ):
        admitted = await route_query(
            bound,
            _db_returning([_north_rule()] if secured else [], text_dimension_table="sales"),
            principal=_NORTH_MANAGER if secured else None,
        )

    assert admitted.route_type == artifact
    assert (admitted.security_compiled is not None) is secured
    assert not admitted.aggregate_skipped_reasons
    assert admitted.filter_columns_missing == []

    @asynccontextmanager
    async def savepoint():
        yield

    db = AsyncMock()
    db.begin_nested = savepoint
    db.execute = AsyncMock(return_value=types.SimpleNamespace(one_or_none=lambda: None))
    execution_bound = _execution_bound()
    execution_bound.source_evidence.rendered_sql = sql
    execution_bound.source_evidence.rendered_security_stage = "pre_injection"
    execution = AsyncMock(side_effect=[
        ArtifactGenerationChangedError("refreshed underneath the scan"),
        ([{"region_code": "NORTH", "revenue": 1}], 0, ["region_code", "revenue"], types.SimpleNamespace()),
    ])
    with patch.object(qr_routed_execution, "execute_routed_query", execution), patch.object(
        qr_query_rewriter, "rewrite_for_source", AsyncMock(return_value=sql),
    ), patch.object(qr_query_success_log, "record_query_success", AsyncMock()), patch(
        "src.api.query_failure_log._log_query_failure", AsyncMock(),
    ):
        rows, *_, recovered = await routes.execute_with_observation(
            bound=execution_bound, decision=admitted, db=db,
            user_identity="alice@x", tenant_id="tenant-1",
        )

    assert rows == [{"region_code": "NORTH", "revenue": 1}]
    assert recovered.route_type == "source"
    assert ("'NORTH'" in recovered.rewritten_query) is secured
    codes = (
        ["artifact_generation_changed", "grain_missing"] if artifact == "aggregate"
        else ["connection_behaviour_differs", "grain_missing"]
    )
    assert sorted(recovered.aggregate_skipped_reasons) == codes
    assert recovered.pocket_skipped_reason == (
        "artifact_generation_changed" if artifact == "pocket" else None
    )
    assert recovered.filter_columns_missing == ["country"]
    stored, route = await _stored_miss_and_route_trace(recovered)
    assert stored == "aggregate_skip:" + ",".join(codes)
    assert classify_reason(stored) == BUILD
    assert sorted(route["aggregate_skipped_reasons"]) == codes
    assert route["filter_columns_missing"] == ["country"]


@pytest.mark.parametrize("secured", [False, True])
@pytest.mark.parametrize("gate", ["model_disabled", "aggregations_disabled", "raw_route"])
async def test_source_only_gate_stores_its_code_and_never_build_demand(secured, gate):
    """A gate that skips the matcher stores its own declared code as the miss,
    with and without row security. The code is never build demand, and only a
    gate that also skips pocket matching excludes pocket demand. The route's
    sentence stays on the trace and still classifies."""
    from shared.miss_reason_taxonomy import INELIGIBLE, classify_reason, is_pocket_excluded_reason

    measure = make_measure("revenue")
    region = make_dimension("region_code")
    force_route = None
    if gate == "raw_route" and not secured:
        # Ungrouped detail rows the raw renderer cannot serve fall back to source.
        bound = _bind("SELECT region_code FROM sales", [], [region])
        bound.logical_query.has_unresolvable_where = True
        force_route, code = "raw", "raw_detail_rows"
    elif gate == "raw_route":
        bound = _bind(
            "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code",
            [measure], [region],
        )
        bound.logical_query.has_complex_sql = True
        force_route, code = "raw", "row_security_raw_route"
    else:
        bound = _bind(
            "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code",
            [measure], [region],
        )
        if gate == "model_disabled":
            bound.model.status = "disabled"
        else:
            bound.model.aggregations_enabled = False
        code = gate
    with patch(_PATCH_LOAD, new_callable=AsyncMock) as load:
        load.return_value = []
        decision = await route_query(
            bound, _db_returning([_north_rule()] if secured else []),
            principal=_NORTH_MANAGER if secured else None, force_route=force_route,
        )

    load.assert_not_called()
    assert decision.route_type == "source"
    assert decision.log_miss is True
    from src.api._sql_disclosure import project_route_diagnostics

    public = project_route_diagnostics(
        decision, ["north"] if secured else [], entitled=False, force_route=force_route,
    )
    expected = {
        "model_disabled": "model is disabled",
        "aggregations_disabled": "aggregations are disabled",
        "raw_route": "requested raw route",
    }
    assert expected[gate] in public["reason"]
    assert ("Row security applied" in public["reason"]) is secured
    assert "north" not in public["reason"].lower()
    assert decision.aggregate_skipped_reasons == [code]
    stored, route = await _stored_miss_and_route_trace(decision)
    assert stored == f"aggregate_skip:{code}"
    assert route["aggregate_skipped_reasons"] == [code]
    assert classify_reason(stored) == INELIGIBLE
    assert is_pocket_excluded_reason(stored) is (code != "raw_detail_rows")
    assert classify_reason(route["reason"]) == INELIGIBLE


async def test_structural_source_reason_under_row_security_is_named_and_alerted():
    """With row security active, a query over invalid semantic objects names
    them in the route reason and leaves the Model Health alert, exactly as
    without row security; a forced fast path over a disabled model is refused
    with the structural reason (Bug-14113)."""
    from shared.miss_reason_taxonomy import INELIGIBLE, classify_reason, is_pocket_excluded_reason
    from src.routing.router import NoAggregateMatchError

    measure = make_measure("revenue")
    region = make_dimension("region_code")
    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bound = _bind(sql, [measure], [region])
    bound.uses_invalid_objects = [("measure", "revenue")]
    with patch(_PATCH_LOAD, new_callable=AsyncMock) as load, patch(
        "src.routing.router._record_query_fallback_alert", new_callable=AsyncMock,
    ) as alert:
        decision = await route_query(
            bound, _db_returning([_north_rule()]), principal=_NORTH_MANAGER,
        )

    load.assert_not_called()
    alert.assert_awaited_once()
    assert decision.route_type == "source"
    assert "Query references invalid semantic objects" in decision.reason
    assert "measure:revenue" in decision.reason
    from src.api._sql_disclosure import project_route_diagnostics

    public = project_route_diagnostics(decision, ["north"], entitled=False)
    assert "invalid" in public["reason"].lower()
    assert "Row security applied" in public["reason"]
    assert "revenue" not in public["reason"].lower()
    assert "north" not in public["reason"].lower()
    assert public["aggregate_id"] is None and public["pocket_id"] is None
    assert classify_reason("aggregate_skip:" + decision.aggregate_skipped_reasons[0]) == INELIGIBLE
    assert classify_reason(decision.reason) == INELIGIBLE
    assert is_pocket_excluded_reason(decision.reason)

    disabled = _bind(sql, [measure], [region])
    disabled.model.status = "disabled"
    with patch(_PATCH_LOAD, new_callable=AsyncMock), pytest.raises(
        NoAggregateMatchError, match="the model is disabled",
    ):
        await route_query(
            disabled, _db_returning([_north_rule()]), principal=_NORTH_MANAGER,
            force_route="aggregate",
        )


async def test_unprojected_security_field_parity_reason_stays_private_on_source_and_forced_422():
    from dataclasses import replace
    from shared.security.predicate_compiler import compile_row_security
    from src.api.governed_query import _route_prepared_query
    from src.ir.logical_query import PocketMatchResult
    from test_cross_connection_parity import CASE_INSENSITIVE, CASE_SENSITIVE, _conn

    measure = make_measure("revenue")
    bound = _bind("SELECT SUM(revenue) FROM sales", [measure], [])
    aggregate = make_aggregate(["security_region"], [make_agg_col(measure)])
    aggregate.grain_physical_cols = ["stored_region"]
    security_column_id = uuid.uuid4()
    principal = Principal("alice@x", roles=frozenset({"restricted"}))
    db = _db_returning([_role_rule(
        "security_region", "in('security_region', 'PRIVATE_VALUE')", ["restricted"],
    )])
    compiled = await compile_row_security(bound.model.id, principal, db, model_scope={
        "group_id": "sales", "groups": {"sales": {"sales"}},
        "dimensions": {"security_region": {
            "families": {"sales"}, "column_name": "region", "owners": (("region", "sales"),),
            "column_id": str(security_column_id), "data_type": "text",
        }},
    })
    # This synthetic bound query has no source catalogue for owner-aware SQL.
    compiled = replace(compiled, security_column_owners=())
    source = _conn(uuid.uuid4(), CASE_SENSITIVE)
    target = _conn(uuid.uuid4(), CASE_INSENSITIVE)
    security_column = types.SimpleNamespace(data_type="text")
    with (
        patch(_PATCH_LOAD, new=AsyncMock(return_value=[aggregate])),
        patch("src.routing.cross_connection_parity.artifact_connections",
              new=AsyncMock(return_value=(source, target))),
        patch("src.rewrite.snapshot_graph_resolvers.resolve_columns_by_id",
              new=AsyncMock(return_value={security_column_id: security_column})),
    ):
        decision = await route_query(bound, db, row_security=compiled)
        with pytest.raises(HTTPException) as exc:
            await _route_prepared_query(
                types.SimpleNamespace(bound=bound, persona=None, compiled_rls=compiled),
                types.SimpleNamespace(force_route="aggregate", canonical_sql=False),
                db, principal=principal, user_identity=principal.user_identity, tenant_id="test",
            )

    assert decision.route_type == "source"
    assert exc.value.status_code == 422
    assert "requested aggregate route" in exc.value.detail["message"]
    for message in (decision.reason, str(exc.value.__cause__)):
        assert "text" in message
        assert "security_region" not in message
        assert "region" not in message
        assert "PRIVATE_VALUE" not in message

    pocket = types.SimpleNamespace(id="test-pocket")
    with (
        patch(_PATCH_LOAD, new=AsyncMock(return_value=[])),
        patch("src.routing.router.find_best_pocket",
              new=AsyncMock(return_value=PocketMatchResult(pocket=pocket))),
        patch("src.routing.router._pocket_is_rls_safe", return_value=True),
        patch("src.routing.cross_connection_parity.artifact_connections",
              new=AsyncMock(return_value=(source, target))),
        patch("src.rewrite.snapshot_graph_resolvers.resolve_columns_by_id",
              new=AsyncMock(return_value={security_column_id: security_column})),
    ):
        pocket_decision = await route_query(bound, db, row_security=compiled)
        with pytest.raises(HTTPException) as pocket_exc:
            await _route_prepared_query(
                types.SimpleNamespace(bound=bound, persona=None, compiled_rls=compiled),
                types.SimpleNamespace(force_route="pocket", canonical_sql=False),
                db, principal=principal, user_identity=principal.user_identity, tenant_id="test",
            )

    assert pocket_decision.route_type == "source"
    assert pocket_exc.value.status_code == 422
    assert "requested pocket route" in pocket_exc.value.detail["message"]
    for message in (pocket_decision.reason, str(pocket_exc.value.__cause__)):
        assert "constitution 4.17" in message
        assert "security_region" not in message
        assert "region" not in message
        assert "PRIVATE_VALUE" not in message


def _same_connection_for_quantile(connector):
    from test_cross_connection_parity import CASE_SENSITIVE, _conn

    connection = _conn("quantile-source", CASE_SENSITIVE)
    connection.connection_type = connector
    return AsyncMock(return_value=(connection, connection))


async def test_rls_aggregate_rejects_approximate_percentile():
    """Bug-7772: the RLS aggregate-serving path must apply the same percentile-
    exactness gate as the normal path. Without this gate, an RLS query can be
    served from an aggregate whose quantile columns are approximate (e.g.
    BigQuery APPROX_QUANTILES), returning WRONG percentile values."""
    m = make_measure("revenue")
    d = make_dimension("region_code")
    # Aggregate with a p50 column and security column in grain (RLS-safe).
    agg_col = make_agg_col(m, stat_type="p50")
    agg = make_aggregate(["region_code"], [agg_col])

    # Query uses MEDIAN -> agg_function="p50" on the select expression.
    sql = "SELECT region_code, MEDIAN(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])
    # Manually set the select_expressions to include a percentile function
    # (the IR parser may or may not map MEDIAN -> p50; set it explicitly).
    bq.logical_query.select_expressions = [
        types.SimpleNamespace(
            raw_text="MEDIAN(revenue)", alias=None,
            classification="analytical", agg_function="p50",
            inner_column="revenue", inner_literal=None,
            composable=False, agg_functions=[], inner_aggregates=[],
        ),
    ]

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    principal = Principal(
        user_identity="alice@x", roles=frozenset({"region_manager_north"})
    )
    db = _db_returning([rule])

    # Patch source dialect to BigQuery (approximate quantiles).
    from shared.artifact_target_binding import record_current_function_semantics

    agg.built_for_storage_binding = {}
    record_current_function_semantics(agg)
    with (
        patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load,
        patch(
            "src.routing.cross_connection_parity.artifact_connections",
            _same_connection_for_quantile("bigquery"),
        ),
    ):
        mock_load.return_value = [agg]
        decision = await route_query(bq, db, principal=principal)

    # The aggregate MUST NOT be served (wrong numbers for percentile).
    assert decision.route_type == "source", (
        f"Bug-7772: RLS path served aggregate with approximate percentile! "
        f"route={decision.route_type}, reason={decision.reason}"
    )
    assert decision.aggregate_id is None
    assert "\"region_code\" = 'NORTH'" in decision.rewritten_query


async def test_rls_aggregate_serves_exact_percentile():
    """Bug-7772 positive path: when the source dialect is exact (postgresql),
    the RLS path SHOULD serve the aggregate for percentile queries."""
    m = make_measure("revenue")
    d = make_dimension("region_code")
    agg_col = make_agg_col(m, stat_type="p50")
    agg = make_aggregate(["region_code"], [agg_col])

    sql = "SELECT region_code, MEDIAN(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])
    bq.logical_query.select_expressions = [
        types.SimpleNamespace(
            raw_text="MEDIAN(revenue)", alias=None,
            classification="analytical", agg_function="p50",
            inner_column="revenue", inner_literal=None,
            composable=False, agg_functions=[], inner_aggregates=[],
        ),
    ]

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    principal = Principal(
        user_identity="alice@x", roles=frozenset({"region_manager_north"})
    )
    db = _db_returning([rule])

    # Patch source dialect to PostgreSQL (exact quantiles).
    with (
        patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load,
        patch(
            "src.routing.cross_connection_parity.artifact_connections",
            _same_connection_for_quantile("postgresql"),
        ),
    ):
        mock_load.return_value = [agg]
        decision = await route_query(bq, db, principal=principal)

    # Exact source -> aggregate SHOULD be served.
    assert decision.route_type == "aggregate", (
        f"Bug-7772 positive: exact percentile should serve aggregate! "
        f"route={decision.route_type}, reason={decision.reason}"
    )
    assert decision.aggregate_id == str(agg.id)
    assert "\"region_code\" = 'NORTH'" in decision.rewritten_query


async def test_default_agg_quantile_rejects_approximate_percentile_normal_path():
    """Bug-7779 (normal path): a bare measure whose ``default_agg`` is p50 (NO
    explicit MEDIAN/PERCENTILE syntax in the SELECT) must still be held to the
    dialect-exactness gate. Against a BigQuery source (APPROX_QUANTILES) the
    query must route to SOURCE, not serve the approximate p50 column as exact.

    Before the fix ``_query_uses_percentile`` inspected only SELECT
    agg_function, so this bypassed the gate and served wrong numbers (the exact
    p90 of [1,100] is 90.1 but the APPROX boundary is 100)."""
    # default_agg=p50, is_additive default True: the semantic inventory must
    # still recognise this as a quantile request.
    m = make_measure("median_latency", default_agg="p50")
    d = make_dimension("region_code")
    agg = make_aggregate(["region_code"], [make_agg_col(m, stat_type="p50")])

    sql = "SELECT region_code, median_latency FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])
    # No explicit percentile agg_function on the select expression — the
    # quantile arrives purely via the measure default_agg.
    bq.logical_query.select_expressions = [
        types.SimpleNamespace(
            raw_text="median_latency", alias=None, classification="measure",
            agg_function=None, inner_column="median_latency", inner_literal=None,
            composable=False, agg_functions=[], inner_aggregates=[],
        ),
    ]
    db = _db_returning([])

    from shared.artifact_target_binding import record_current_function_semantics

    agg.built_for_storage_binding = {}
    record_current_function_semantics(agg)
    with (
        patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load,
        patch(
            "src.routing.cross_connection_parity.artifact_connections",
            _same_connection_for_quantile("bigquery"),
        ),
    ):
        mock_load.return_value = [agg]
        decision = await route_query(bq, db)  # no principal (normal path)

    assert decision.route_type == "source", (
        f"Bug-7779: default_agg quantile served approximate aggregate in exact "
        f"mode! route={decision.route_type}, reason={decision.reason}"
    )
    assert decision.aggregate_id is None


async def test_default_agg_quantile_rejects_approximate_percentile_rls_path():
    """Bug-7779 (RLS path): the same default_agg-quantile bypass on the RLS
    serving path. A BigQuery-source aggregate must route to source."""
    m = make_measure("median_latency", default_agg="p50")
    d = make_dimension("region_code")
    agg = make_aggregate(["region_code"], [make_agg_col(m, stat_type="p50")])

    sql = "SELECT region_code, median_latency FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])
    bq.logical_query.select_expressions = [
        types.SimpleNamespace(
            raw_text="median_latency", alias=None, classification="measure",
            agg_function=None, inner_column="median_latency", inner_literal=None,
            composable=False, agg_functions=[], inner_aggregates=[],
        ),
    ]

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    principal = Principal(
        user_identity="alice@x", roles=frozenset({"region_manager_north"})
    )
    db = _db_returning([rule])

    from shared.artifact_target_binding import record_current_function_semantics

    agg.built_for_storage_binding = {}
    record_current_function_semantics(agg)
    with (
        patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load,
        patch(
            "src.routing.cross_connection_parity.artifact_connections",
            _same_connection_for_quantile("bigquery"),
        ),
    ):
        mock_load.return_value = [agg]
        decision = await route_query(bq, db, principal=principal)

    assert decision.route_type == "source", (
        f"Bug-7779 RLS: default_agg quantile served approximate aggregate in "
        f"exact mode! route={decision.route_type}, reason={decision.reason}"
    )
    assert decision.aggregate_id is None


async def test_principal_with_rule_falls_to_source_when_agg_grain_lacks_security_col():
    """Bug-7033: when the security column is NOT in the aggregate grain,
    the aggregate is not served — source route with predicate injection."""
    m = make_measure("revenue")
    d = make_dimension("country")
    # Aggregate grain does NOT include "region_code" (the security column).
    agg = make_aggregate(["country"], [make_agg_col(m)])

    sql = "SELECT country, SUM(revenue) FROM sales GROUP BY country"
    bq = _bind(sql, [m], [d])

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    principal = Principal(
        user_identity="alice@x", roles=frozenset({"region_manager_north"})
    )
    db = _db_returning([rule])

    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = [agg]
        decision = await route_query(bq, db, principal=principal)

    # The aggregate grain lacks the security column, so it cannot be safely
    # filtered — the query falls back to source with predicate injection.
    assert decision.route_type == "source"
    assert decision.aggregate_id is None
    assert "\"region_code\" = 'NORTH'" in decision.rewritten_query
    assert "Row security active" in decision.reason
    assert decision.required_grain == ["country"]
    assert decision.grouped_grain == ["country"]
    assert decision.required_statistics == [("revenue", "sum")]


async def test_malformed_rule_predicate_fails_closed_not_unfiltered():
    # F-007-04 fail closed: if a matched rule's stored predicate is malformed
    # (e.g. it slipped past save-time validation via import or a direct DB
    # edit), route_query must raise RowSecurityCompileError — which the API
    # boundary turns into a 422 — rather than silently routing the query to
    # the source unfiltered or serving an aggregate. The query must NEVER
    # run when the security predicate cannot be compiled.
    from shared.security import RowSecurityCompileError

    m = make_measure("revenue")
    d = make_dimension("region_code")
    agg = make_aggregate(["region_code"], [make_agg_col(m)])

    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])

    rule = _role_rule(
        "region.region_code",
        "garbage(",  # malformed — does not compile
        ["region_manager_north"],
    )
    principal = Principal(
        user_identity="alice@x", roles=frozenset({"region_manager_north"})
    )
    db = _db_returning([rule])

    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = [agg]
        with pytest.raises(RowSecurityCompileError):
            await route_query(bq, db, principal=principal)
        # Fail-closed invariant: the aggregate loader must never be reached
        # for a caller under an (uncompilable but matching) rule.
        mock_load.assert_not_called()


async def test_principal_without_matching_rule_fails_closed_deny_all():
    """F-007-01: a model with a role_predicate rule governs an audience. A
    principal who matches NO rule (here role ``viewer`` vs the rule's
    ``region_manager_north``) is an unmatched member and must be DENIED every
    row — a deny-all predicate routed to source, NOT the unrestricted aggregate
    path the old no-op took."""
    m = make_measure("revenue")
    d = make_dimension("region_code")
    agg = make_aggregate(["region_code"], [make_agg_col(m)])

    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    # Principal has a different role — no rule matches -> fail closed.
    principal = Principal(user_identity="bob@x", roles=frozenset({"viewer"}))
    db = _db_returning([rule])

    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = [agg]
        decision = await route_query(bq, db, principal=principal)

    # Deny-all is not aggregate-safe (no security columns) -> source route with
    # the ``0 = 1`` predicate injected. The unrestricted aggregate is NOT served.
    assert decision.route_type != "aggregate"
    assert decision.aggregate_id is None
    assert "0 = 1" in decision.rewritten_query


async def test_no_principal_is_backwards_compatible():
    """Omitting the principal parameter must behave identically to the
    pre-Phase-5 router — compile_row_security should never be invoked."""
    m = make_measure("revenue")
    d = make_dimension("country")
    agg = make_aggregate(["country"], [make_agg_col(m)])

    sql = "SELECT country, SUM(revenue) FROM sales GROUP BY country"
    bq = _bind(sql, [m], [d])

    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load, \
         patch(_PATCH_COMPILE, new_callable=AsyncMock) as mock_compile:
        mock_load.return_value = [agg]
        decision = await route_query(bq, _db_returning([]))

    assert decision.route_type == "aggregate"
    mock_compile.assert_not_called()


# ---------------------------------------------------------------------------
# Multi-rule composition + user_mapping
# ---------------------------------------------------------------------------


async def test_multiple_matching_rules_are_joined_with_and():
    m = make_measure("revenue")
    d = make_dimension("region_code")

    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])

    r1 = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    r2 = _role_rule(
        "status.flag",
        "dimension_equals('status.flag', 'ACTIVE')",
        ["region_manager_north"],
    )
    principal = Principal(
        user_identity="alice@x", roles=frozenset({"region_manager_north"})
    )
    db = _db_returning([r1, r2])

    # Bug-7033: aggregate matcher runs but the aggregate grain (region_code)
    # does not include all security columns (region_code + flag), so the
    # result falls back to source.
    agg = make_aggregate(["region_code"], [make_agg_col(m)])
    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = [agg]
        decision = await route_query(bq, db, principal=principal)

    assert decision.route_type == "source"
    assert " AND " in decision.rewritten_query
    assert "\"region_code\" = 'NORTH'" in decision.rewritten_query
    assert "\"flag\" = 'ACTIVE'" in decision.rewritten_query


async def test_user_mapping_rule_emits_in_subquery_in_wrap():
    bq, db, principal = _mapped_sales_query()
    agg = make_aggregate(["region_code"], [make_agg_col(bq.resolved_measures[0])])

    # Codex R1: user-mapping predicates reference source-connection tables
    # not present on the aggregate target, so user-mapping rules force source
    # route even when the security column is in the aggregate grain.
    with (
        patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load,
        patch(_PATCH_OWNERS, _load_security_column_owners),
    ):
        mock_load.return_value = [agg]
        decision = await route_query(bq, db, principal=principal)

    assert decision.route_type == "source"
    assert '"region_code" IN (SELECT "tsl_rls_map"."region_code" FROM' in decision.rewritten_query
    assert '"demo_data"."user_region_map"' in decision.rewritten_query
    assert "'alice@x'" in decision.rewritten_query


# ---------------------------------------------------------------------------
# Disabled-rule + role-set edge cases
# ---------------------------------------------------------------------------


async def test_disabled_rule_is_ignored():
    m = make_measure("revenue")
    d = make_dimension("region_code")
    agg = make_aggregate(["region_code"], [make_agg_col(m)])

    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    rule.is_enabled = False
    # The compiler loader filters on is_enabled at the SQL layer — emulate
    # that by simply not returning the disabled rule from our fake db.
    principal = Principal(
        user_identity="alice@x", roles=frozenset({"region_manager_north"})
    )
    db = _db_returning([])  # loader returns nothing → no wrap

    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = [agg]
        decision = await route_query(bq, db, principal=principal)

    assert decision.route_type == "aggregate"
    assert "__ts_sec" not in decision.rewritten_query


# ---------------------------------------------------------------------------
# F-007-01 — per-scan injection: every branch that reads a table is filtered
# ---------------------------------------------------------------------------

_PRED = CompiledPredicate(
    sql_expression="\"region_code\" = 'NORTH'",
    active_rule_ids=("r1",),
    security_dimension_columns=("region_code",),
)


def _selects_scanning_tables(sql: str, dialect: str = "postgres"):
    """Return (select, scanned_table_names) pairs for every SELECT that
    directly scans at least one non-CTE table."""
    ast = sqlglot.parse_one(sql, read=dialect)
    ctes = {c.alias_or_name.lower() for c in ast.find_all(exp.CTE)}
    out = {}
    for table in ast.find_all(exp.Table):
        if table.name.lower() in ctes:
            continue
        sel = table.find_ancestor(exp.Select)
        out.setdefault(id(sel), (sel, set()))[1].add(table.name.lower())
    return [v for v in out.values()]


def _assert_every_scan_filtered(sql: str, dialect: str = "postgres"):
    """Business outcome: each SELECT scanning a physical table carries the
    security predicate in its own WHERE."""
    for sel, tables in _selects_scanning_tables(sql, dialect):
        where = sel.args.get("where")
        assert where is not None, f"unfiltered branch scanning {tables}: {sel.sql()}"
        assert "region_code" in where.sql() and "NORTH" in where.sql(), (
            f"branch scanning {tables} missing security predicate: {sel.sql()}"
        )


def test_union_all_filters_both_branches():
    sql = (
        "SELECT region_code FROM sales WHERE x = 1 "
        "UNION ALL SELECT region_code FROM archive"
    )
    out = _inject_security_where(sql, _PRED)
    _assert_every_scan_filtered(out)
    # The pre-existing branch filter is preserved alongside the predicate.
    assert "x = 1" in out


def test_union_of_same_table_filters_each_branch():
    sql = "SELECT region_code FROM sales UNION ALL SELECT region_code FROM sales"
    out = _inject_security_where(sql, _PRED)
    _assert_every_scan_filtered(out)
    assert out.count("'NORTH'") == 2


def test_scalar_subquery_scan_is_filtered():
    sql = "SELECT region_code, (SELECT MAX(x) FROM other WHERE y = 1) FROM sales"
    out = _inject_security_where(sql, _PRED)
    _assert_every_scan_filtered(out)
    # Both the outer sales scan and the scalar subquery scan are constrained.
    assert out.count("'NORTH'") == 2


def test_subquery_first_from_filters_outer_join_scan():
    sql = (
        "SELECT s.region_code FROM (SELECT * FROM dim WHERE active) AS d "
        "JOIN sales AS s ON d.k = s.k"
    )
    out = _inject_security_where(sql, _PRED)
    _assert_every_scan_filtered(out)


def test_cte_body_scan_is_filtered_and_cte_reference_is_not_double_filtered():
    sql = (
        "WITH c AS (SELECT region_code FROM sales) "
        "SELECT region_code, COUNT(*) FROM c GROUP BY region_code"
    )
    out = _inject_security_where(sql, _PRED)
    ast = sqlglot.parse_one(out, read="postgres")
    cte = next(iter(ast.find_all(exp.CTE)))
    assert "NORTH" in cte.this.sql()
    # Outer SELECT reads only the CTE — no second injection required.
    assert out.count("'NORTH'") == 1


def test_predicate_lands_before_limit():
    sql = "SELECT region_code FROM sales LIMIT 3"
    out = _inject_security_where(sql, _PRED)
    assert "WHERE" in out and "LIMIT 3" in out
    assert out.index("'NORTH'") < out.index("LIMIT 3")


def test_unparseable_sql_is_rejected_not_silently_wrapped():
    with pytest.raises(HTTPException) as exc:
        _inject_security_where("SELECT FROM WHERE LIMIT GROUP !!", _PRED)
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "row_security_unsupported_shape"


def test_query_without_table_scan_is_rejected():
    with pytest.raises(HTTPException) as exc:
        _inject_security_where("SELECT 1", _PRED)
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "row_security_unsupported_shape"


def test_user_mapping_predicate_subquery_is_not_reinjected():
    """The predicate's own IN-subquery must not itself be treated as a
    branch needing injection (infinite/duplicated predicates)."""
    pred = CompiledPredicate(
        sql_expression=(
            '"region_code" IN (SELECT "region_code" FROM "demo_data"."user_region_map" '
            "WHERE \"user_id\" = 'alice@x')"
        ),
        active_rule_ids=("r1",),
        security_dimension_columns=("region_code",),
    )
    sql = "SELECT region_code FROM sales"
    out = _inject_security_where(sql, pred)
    assert out.count("user_region_map") == 1


def test_bigquery_dialect_injects_instead_of_wrapping():
    """F-007-03: target-dialect predicate (backticks) must parse and inject
    under the target dialect instead of falling back to the subquery wrap."""
    pred = CompiledPredicate(
        sql_expression="`region_code` = 'NORTH'",
        active_rule_ids=("r1",),
        security_dimension_columns=("region_code",),
        # Bug-8396: a backtick-quoted expression IS BigQuery-compiled; the
        # producer must say so, otherwise the identifier cannot be read back.
        compile_connector="bigquery",
    )
    sql = "SELECT region_code FROM sales LIMIT 3"
    out = _inject_security_where(sql, pred, dialect="bigquery")
    assert "__ts_sec" not in out
    assert "WHERE" in out and "LIMIT 3" in out
    assert out.index("NORTH") < out.index("LIMIT 3")


# ---------------------------------------------------------------------------
# Bug-1070 — OR-WHERE precedence: the security predicate must constrain the
# WHOLE existing WHERE, never just the right-most OR branch
# ---------------------------------------------------------------------------


def _assert_predicate_never_under_or(out_sql: str, dialect: str = "postgres"):
    """Re-parse the emitted SQL and assert that no occurrence of the
    security predicate sits beneath an OR node — i.e. the database will
    apply it to every row, not just one OR branch."""
    ast = sqlglot.parse_one(out_sql, read=dialect)
    found = 0
    for eq in ast.find_all(exp.EQ):
        if eq.this.sql(dialect=dialect).strip('"`') != "region_code":
            continue
        if "NORTH" not in eq.sql(dialect=dialect):
            continue
        found += 1
        node = eq.parent
        while node is not None and not isinstance(node, exp.Where):
            assert not isinstance(node, exp.Or), (
                f"security predicate is absorbed into an OR branch: {out_sql}"
            )
            node = node.parent
    assert found, f"security predicate missing from output: {out_sql}"


def test_top_level_or_where_is_parenthesized_before_and():
    """The live Bug-1070 shape: WHERE A OR B must become (A OR B) AND pred,
    never A OR (B AND pred)."""
    sql = (
        "SELECT payment_status, COUNT(*) FROM sales "
        "WHERE region = 'LON' OR country = 'GB' GROUP BY payment_status"
    )
    out = _inject_security_where(sql, _PRED)
    _assert_predicate_never_under_or(out)
    # Both user branches survive inside the parenthesized group.
    assert "'LON'" in out and "'GB'" in out
    # Top-level WHERE connective is AND with the predicate as a conjunct.
    where = sqlglot.parse_one(out, read="postgres").find(exp.Where)
    assert isinstance(where.this, exp.And)


def test_nested_or_of_ands_where_is_parenthesized():
    sql = (
        "SELECT region_code FROM sales "
        "WHERE (a = 1 AND b = 2) OR (c = 3 AND d = 4)"
    )
    out = _inject_security_where(sql, _PRED)
    _assert_predicate_never_under_or(out)


def test_or_where_in_scalar_subquery_branch_is_parenthesized():
    sql = (
        "SELECT region_code, "
        "(SELECT MAX(x) FROM other WHERE y = 1 OR z = 2) FROM sales"
    )
    out = _inject_security_where(sql, _PRED)
    _assert_every_scan_filtered(out)
    _assert_predicate_never_under_or(out)
    assert out.count("'NORTH'") == 2


def test_or_where_in_union_branch_is_parenthesized():
    sql = (
        "SELECT region_code FROM sales WHERE x = 1 OR y = 2 "
        "UNION ALL SELECT region_code FROM archive WHERE z = 3"
    )
    out = _inject_security_where(sql, _PRED)
    _assert_every_scan_filtered(out)
    _assert_predicate_never_under_or(out)
    assert out.count("'NORTH'") == 2


# ---------------------------------------------------------------------------
# Bug-1071 — CTE-alias / physical-table name collision must be scope-aware
# ---------------------------------------------------------------------------


def test_cte_shadowing_physical_table_still_filters_the_body_scan():
    """A CTE named like the physical table must not exempt the physical
    scan inside its own body (bare-name exclusion bug)."""
    sql = (
        "WITH sales AS (SELECT region_code FROM sales) "
        "SELECT region_code FROM sales "
        "UNION ALL SELECT region_code FROM other_table"
    )
    out = _inject_security_where(sql, _PRED)
    # Exactly two physical scans: the CTE body's sales + other_table.
    # The outer FROM sales is a CTE reference and must not be re-filtered.
    assert out.count("'NORTH'") == 2
    ast = sqlglot.parse_one(out, read="postgres")
    cte = next(iter(ast.find_all(exp.CTE)))
    assert "NORTH" in cte.this.sql()


def test_insert_select_target_is_rejected_fail_closed():
    """Scope analysis never visits the INSERT target table — the sweep
    must reject rather than run it unfiltered."""
    with pytest.raises(HTTPException) as exc:
        _inject_security_where("INSERT INTO tgt SELECT region_code FROM sales", _PRED)
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "row_security_unsupported_shape"


# ---------------------------------------------------------------------------
# F-007-02 — claim/scope attribute sources enforced at query time
# ---------------------------------------------------------------------------


async def test_saml_claim_rule_fires_for_principal_with_claim():
    m = make_measure("revenue")
    d = make_dimension("region_code")
    agg = make_aggregate(["region_code"], [make_agg_col(m)])

    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["sales-emea"],
        attribute_source="saml_claim",
        attribute_claim_name="department",
    )
    principal = Principal(
        user_identity="alice@x",
        roles=frozenset({"viewer"}),
        claims={"department": ["sales-emea", "back-office"]},
    )
    db = _db_returning([rule])

    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = [agg]
        decision = await route_query(bq, db, principal=principal)

    # Bug-7033: the aggregate is RLS-safe (grain includes region_code).
    assert decision.route_type == "aggregate"
    assert "\"region_code\" = 'NORTH'" in decision.rewritten_query


async def test_idp_group_rule_fires_for_principal_derived_from_current_user():
    # F-007-12: an idp_group-sourced row-security rule must fire for a principal
    # whose groups are derived from the current user (the SSO group path), and
    # inject the predicate into the query (aggregate or source).
    m = make_measure("revenue")
    d = make_dimension("region_code")

    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["finance-analysts"],
        attribute_source="idp_group",
    )
    principal = Principal.from_current_user(types.SimpleNamespace(
        email="dana@x",
        user_id="dana@x",
        role="viewer",
        groups=["finance-analysts", "all-staff"],
    ))
    db = _db_returning([rule])

    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = []  # no aggregates available
        decision = await route_query(bq, db, principal=principal)

    assert decision.route_type == "source"
    assert "\"region_code\" = 'NORTH'" in decision.rewritten_query


async def test_saml_claim_rule_without_claim_fails_closed():
    """F-007-01: a saml_claim rule that does not fire (the principal carries no
    matching claim) still leaves the principal an unmatched member of a governed
    audience, so RLS fails CLOSED (deny-all -> source), not the unrestricted
    aggregate path. The claim not matching is exactly the typo/drift case the
    fail-closed rule protects against."""
    m = make_measure("revenue")
    d = make_dimension("region_code")
    agg = make_aggregate(["region_code"], [make_agg_col(m)])

    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["sales-emea"],
        attribute_source="saml_claim",
        attribute_claim_name="department",
    )
    principal = Principal(
        user_identity="bob@x", roles=frozenset({"viewer"}), claims={},
    )
    db = _db_returning([rule])

    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = [agg]
        decision = await route_query(bq, db, principal=principal)

    assert decision.route_type != "aggregate"
    assert "0 = 1" in decision.rewritten_query


async def test_oidc_scope_rule_fires_for_space_delimited_scope_string():
    m = make_measure("revenue")
    d = make_dimension("region_code")

    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["reports:read"],
        attribute_source="oidc_scope",
        attribute_claim_name="scope",
    )
    principal = Principal(
        user_identity="carol@x",
        roles=frozenset({"viewer"}),
        claims={"scope": "openid profile reports:read"},
    )
    db = _db_returning([rule])

    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = []  # no aggregates available
        decision = await route_query(bq, db, principal=principal)

    assert decision.route_type == "source"
    assert "\"region_code\" = 'NORTH'" in decision.rewritten_query


def test_principal_from_current_user_carries_claims():
    user = types.SimpleNamespace(
        email="alice@x",
        user_id="alice@x",
        role="viewer",
        groups=["g1"],
        claims={"department": "sales-emea", "scope": "openid reports:read"},
    )
    p = Principal.from_current_user(user)
    assert p.claims == {"department": "sales-emea", "scope": "openid reports:read"}
    assert p.groups == frozenset({"g1"})


async def test_forced_raw_rls_complex_shape_downgrades_to_source_non_silently():
    """Bug-7029: a force_route="raw" request whose shape the raw builder cannot
    render (e.g. a UNION / complex SQL) under active RLS must downgrade to the
    source route with the predicate injected — and the downgrade must NOT be
    silent: the route is "source" and the reason explicitly records that the
    forced raw route was downgraded (and why)."""
    m = make_measure("revenue")
    d = make_dimension("region_code")

    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])
    # Simulate a shape the raw builder cannot serve (UNION / complex SQL).
    bq.logical_query.has_complex_sql = True

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    principal = Principal(
        user_identity="alice@x", roles=frozenset({"region_manager_north"})
    )
    db = _db_returning([rule])

    with patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load:
        mock_load.return_value = []
        decision = await route_query(
            bq, db, principal=principal, force_route="raw",
        )

    # Runs correctly (fail-closed): source route, predicate injected.
    assert decision.route_type == "source"
    assert "\"region_code\" = 'NORTH'" in decision.rewritten_query
    # Non-silent: the reason names the forced-raw -> source downgrade.
    assert "force_route=raw downgraded to source" in decision.reason


# ---------------------------------------------------------------------------
# Bug-8396 [CRITICAL] — cross-connector RLS predicate must not degrade to a
# constant. ``CompiledPredicate.sql_expression`` is quoted in the SOURCE
# connector's dialect, but an aggregate may be materialised into a target on a
# DIFFERENT connector (aggregates, unlike pockets, have no cross-connector
# rejection: scheduler/src/jobs/full_refresh.py builds a BigQuery/Spark target
# from a PostgreSQL source through the cross-DB path). Re-parsing
# ``NOT "region_code" = 'EMEA'`` with ``read="bigquery"`` degrades the quoted
# identifier to a STRING LITERAL, so the predicate becomes the constant-true
# ``NOT 'region_code' = 'EMEA'`` and EVERY row is served.
# ---------------------------------------------------------------------------

_PG_NEGATED_PRED = CompiledPredicate(
    sql_expression="(NOT \"region_code\" = 'EMEA')",
    active_rule_ids=("r1",),
    security_dimension_columns=("region_code",),
    compile_connector="postgresql",
)


@pytest.mark.parametrize("exec_dialect", ["bigquery", "spark"])
def test_bug8396_pg_predicate_served_on_other_dialect_still_filters(exec_dialect):
    """A PostgreSQL-compiled predicate served from a BigQuery/Spark aggregate
    target must still be a COLUMN comparison, never a constant-true literal
    comparison that admits every row."""
    sql = "SELECT region_code, SUM(amount) FROM agg_sales GROUP BY region_code"
    out = _inject_security_where(
        sql, _PG_NEGATED_PRED, dialect=exec_dialect,
    )
    ast = sqlglot.parse_one(out, read=exec_dialect)
    where = ast.find(exp.Where)
    assert where is not None, "no WHERE injected"
    cols = {c.name for c in where.find_all(exp.Column)}
    # THE bypass signature: the security column survived as an identifier.
    assert "region_code" in cols, (
        f"RLS BYPASS: security column degraded away under {exec_dialect}: {out}"
    )
    # And it must not have become a bare string literal on the left-hand side.
    literals = {
        l.this for l in where.find_all(exp.Literal) if l.is_string
    }
    assert "region_code" not in literals, (
        f"RLS BYPASS: security column became a string literal: {out}"
    )


def test_bug8396_predicate_mislabelled_compile_dialect_is_rejected():
    """Defence in depth: if the recorded compile dialect does not actually
    parse the expression into columns, refuse to serve rather than execute a
    predicate that would filter nothing."""
    bad = CompiledPredicate(
        sql_expression="(NOT \"region_code\" = 'EMEA')",
        active_rule_ids=("r1",),
        security_dimension_columns=("region_code",),
        # Wrong: the expression is PostgreSQL-quoted, not BigQuery-quoted.
        compile_connector="bigquery",
    )
    with pytest.raises(HTTPException) as exc:
        _inject_security_where(
            "SELECT region_code FROM agg_sales", bad, dialect="bigquery",
        )
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "row_security_unsupported_shape"


def test_bug8396_deny_all_sentinel_still_injects_cross_dialect():
    """``0 = 1`` references no column and must remain injectable in every
    dialect — the fail-closed sentinel must not become fail-open OR error."""
    deny = CompiledPredicate(
        sql_expression="0 = 1",
        active_rule_ids=("__deny_all__",),
        security_dimension_columns=(),
        compile_connector="postgresql",
    )
    out = _inject_security_where(
        "SELECT region_code FROM agg_sales", deny, dialect="bigquery",
    )
    assert "0 = 1" in out.replace("0=1", "0 = 1")


def test_bug8396_same_dialect_predicate_is_passed_through_unchanged():
    """No gratuitous rewrite when compile and execution dialects agree."""
    out = _inject_security_where(
        "SELECT region_code FROM sales", _PG_NEGATED_PRED, dialect="postgres",
    )
    assert '"region_code"' in out
    assert "'EMEA'" in out


# --- Fable R1 deep-review, tests_to_promote (applied verbatim) --------------
# Two fail-closed branches of the Bug-8396 conversion that the lane's own
# tests did not reach: an unsupported connector token, and the SimpleNamespace
# the Bug-7033-F1 rename block hands the injector.


def test_bug8396_unknown_connector_token_requires_identical_tokens():
    """A connector token outside the supported set must never be transpiled on
    a guess: identical tokens pass through, any cross-token move rejects, and
    the injector converts the rejection into a 403 — never unfiltered SQL."""
    from src.security import RowSecurityDialectError, render_predicate_for_dialect
    pred = CompiledPredicate(
        sql_expression="(\"region_code\" = 'EMEA')",
        active_rule_ids=("r1",),
        security_dimension_columns=("region_code",),
        compile_connector="mysteryql",
    )
    assert render_predicate_for_dialect(pred, "mysteryql") == pred.sql_expression
    with pytest.raises(RowSecurityDialectError):
        render_predicate_for_dialect(pred, "bigquery")
    pg = CompiledPredicate(
        sql_expression="(\"region_code\" = 'EMEA')",
        active_rule_ids=("r1",),
        security_dimension_columns=("region_code",),
        compile_connector="postgresql",
    )
    with pytest.raises(RowSecurityDialectError):
        render_predicate_for_dialect(pg, "mysteryql")
    with pytest.raises(HTTPException) as exc:
        _inject_security_where("SELECT region_code FROM agg_sales", pred, dialect="bigquery")
    assert exc.value.status_code == 403


def test_bug8396_renamed_physical_predicate_converts_cross_dialect():
    """The Bug-7033-F1 rename block hands the injector a SimpleNamespace with
    PHYSICAL column names in the SOURCE dialect and a restamped
    compile_connector; the conversion must carry the physical column intact
    into the aggregate dialect (no coverage existed for this combination)."""
    renamed = types.SimpleNamespace(
        sql_expression="\"dim_region_region_code\" = 'NORTH'",
        active_rule_ids=("r1",),
        security_dimension_columns=("dim_region_region_code",),
        mapping_source_ids=(),
        applied_rules=(),
        compile_connector="postgresql",
    )
    out = _inject_security_where(
        "SELECT dim_region_region_code, SUM(amount) AS amt "
        "FROM agg_sales GROUP BY dim_region_region_code",
        renamed, dialect="bigquery",
    )
    ast = sqlglot.parse_one(out, read="bigquery")
    where = ast.find(exp.Where)
    cols = {c.name for c in where.find_all(exp.Column)}
    assert "dim_region_region_code" in cols, out
    literals = {l.this for l in where.find_all(exp.Literal) if l.is_string}
    assert "dim_region_region_code" not in literals, out


# ---------------------------------------------------------------------------
# R-001: RLS aggregate serving must not 403 when the SOURCE owner is populated
# ---------------------------------------------------------------------------

async def test_r001_rls_aggregate_served_when_owners_populated():
    """R-001 regression: with the security column's real SOURCE owner populated
    (the production shape ``_load_security_column_owners`` returns), an RLS-safe
    aggregate must still SERVE, not 403. The aggregate rewrite scans a single
    materialised aggregate table, never the source owner (``sales``), so the
    owner-not-scanned fail-closed guard (F-007-05/Bug-8896 — a source self-join
    disambiguation) must be suppressed on this single-scan acceleration path.

    Escape guarded: the RLS aggregate serving tests compile against a mock DB
    with empty ``security_column_owners``, so the owners-populated path here was
    never exercised."""
    m = make_measure("revenue")
    d = make_dimension("region_code")
    agg = make_aggregate(["region_code"], [make_agg_col(m)])

    sql = "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code"
    bq = _bind(sql, [m], [d])

    rule = _role_rule(
        "region.region_code",
        "dimension_equals('region.region_code', 'NORTH')",
        ["region_manager_north"],
    )
    principal = Principal(
        user_identity="alice@x", roles=frozenset({"region_manager_north"})
    )
    db = _db_returning([rule])

    with (
        patch(_PATCH_LOAD, new_callable=AsyncMock) as mock_load,
        patch(_PATCH_OWNERS, new_callable=AsyncMock) as mock_owners,
    ):
        mock_load.return_value = [agg]
        mock_owners.side_effect = partial(_load_text_security_metadata, owners=(("region_code", "sales"),))
        decision = await route_query(bq, db, principal=principal)

    # Served (NOT 403): predicate injected onto the single aggregate scan.
    assert decision.route_type == "aggregate"
    assert decision.aggregate_id == str(agg.id)
    assert "\"region_code\" = 'NORTH'" in decision.rewritten_query
    assert "RLS-safe aggregate" in decision.reason
