"""Bug-10330 source matrix: canonical build SQL is translated once, when sent, for
every supported database — as a cross-database source SELECT and as a same-database
CREATE TABLE AS. Before, only PostgreSQL sources were ever tested."""
from __future__ import annotations

import pytest
import sqlglot

from shared.semantic.materialization_plan import (
    _CAPABILITIES,
    MaterializationPlan,
    render_materialization_plan,
)

# The shape the query router emits for an aggregate build in canonical PostgreSQL.
CANONICAL = (
    'SELECT "dim_event_type"."financial_impact" AS "financial_impact", '
    'DATE_TRUNC(\'month\', "fact"."event_date") AS "event_month", '
    'ROUND(SUM("fact"."amount"), 2) AS "amount__sum", '
    'COUNT("fact"."amount") AS "amount__count", '
    'MIN("fact"."amount") AS "amount__min", MAX("fact"."amount") AS "amount__max", '
    'SUM(CASE WHEN "fact"."amount" > 0 THEN 1 ELSE 0 END) AS "positive__sum", '
    'COALESCE(SUM("fact"."qty") * 1.0 / NULLIF(COUNT("fact"."qty"), 0), 0) AS "qty__avg", '
    'COUNT(*) AS "__row_count__count" '
    'FROM "proj"."sales"."fact_events" AS "fact" '
    'LEFT JOIN "proj"."sales"."dim_event_type" AS "dim_event_type" '
    'ON "fact"."event_type_id" = "dim_event_type"."id" '
    "GROUP BY 1, 2"
)
CONNECTORS = sorted(_CAPABILITIES)


@pytest.mark.parametrize("source", CONNECTORS)
def test_cross_database_select_is_translated_once_for_every_source(source):
    rendered = render_materialization_plan(
        MaterializationPlan(
            drop_sql=None, create_sql='CREATE TABLE "aggs"."a__staging" ("x" NUMERIC(38, 2))',
            select_sql=CANONICAL, column_defs=(("x", "NUMERIC(38, 2)"),),
        ),
        target_connector="postgresql", source_connector=source,
    )
    dialect = _CAPABILITIES[source].sqlglot_dialect
    # The result is valid SQL of the source dialect, and says the same thing.
    reparsed = sqlglot.parse_one(rendered.select_sql, read=dialect)
    assert sqlglot.transpile(reparsed.sql(dialect=dialect), read=dialect, write="postgres")
    assert "financial_impact" in rendered.select_sql and "amount__sum" in rendered.select_sql


@pytest.mark.parametrize("target", CONNECTORS)
def test_same_database_ctas_is_translated_once_for_every_target(target):
    rendered = render_materialization_plan(
        MaterializationPlan(
            drop_sql='DROP TABLE IF EXISTS "aggs"."a"',
            create_sql=f'CREATE TABLE "aggs"."a"\nAS\n{CANONICAL}',
        ),
        target_connector=target,
    )
    dialect = _CAPABILITIES[target].sqlglot_dialect
    for statement in rendered.statements:
        sqlglot.parse_one(statement, read=dialect)
    assert "amount__sum" in rendered.statements[-1]


def test_bigquery_output_uses_bigquery_identifiers():
    rendered = render_materialization_plan(
        MaterializationPlan(drop_sql=None, create_sql='CREATE TABLE "aggs"."a" ("x" INT)',
                            select_sql=CANONICAL, column_defs=(("x", "INT"),)),
        target_connector="postgresql", source_connector="bigquery",
    )
    assert "`dim_event_type`.`financial_impact`" in rendered.select_sql
    assert '"' not in rendered.select_sql


def test_source_dialect_sql_is_what_broke_before():
    """The regression: SQL already in BigQuery syntax was read as PostgreSQL."""
    bigquery_sql = sqlglot.transpile(CANONICAL, read="postgres", write="bigquery")[0]
    with pytest.raises(Exception):
        render_materialization_plan(
            MaterializationPlan(drop_sql=None, create_sql='CREATE TABLE "aggs"."a" ("x" INT)',
                                select_sql=bigquery_sql, column_defs=(("x", "INT"),)),
            target_connector="postgresql", source_connector="bigquery",
        )


# A calculated measure over a p50 measure, and a per-row calculation aggregated
# as p50, as the router compiles them: exact ordered-set percentiles.
PERCENTILE_BUILD = (
    'SELECT "fact"."region" AS "region", '
    'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "fact"."ticket_amount") * 2 AS "median_x2__calculated", '
    'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "fact"."ticket_amount" * 2) AS "ticket_x2__p50", '
    'COUNT(*) AS "__row_count__count" '
    'FROM "proj"."sales"."fact_tickets" AS "fact" GROUP BY 1'
)


# A declared p50 and p90 over one ordering beside a distinct-count measure.
DISTINCT_PERCENTILE_BUILD = (
    'SELECT "fact"."region" AS "region", '
    'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "fact"."ticket_amount") AS "ticket__p50", '
    'PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY "fact"."ticket_amount") AS "ticket__p90", '
    'COUNT(DISTINCT "fact"."customer_id") AS "customers__count_distinct", '
    'COUNT(*) AS "__row_count__count" '
    'FROM "proj"."sales"."fact_tickets" AS "fact" GROUP BY 1'
)


# Two fractions over one ordering beside COUNT(*); two orderings in separate
# SELECTs; percentiles and a distinct count in separate SELECTs; SELECT DISTINCT.
SHARED_ORDER_PERCENTILE_BUILDS = (
    'SELECT "fact"."region" AS "region", '
    'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "fact"."ticket_amount") AS "ticket__p50", '
    'PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY "fact"."ticket_amount") AS "ticket__p90", '
    'COUNT(*) AS "__row_count__count" '
    'FROM "proj"."sales"."fact_tickets" AS "fact" GROUP BY 1',
    'SELECT "a"."region" AS "region", "a"."p50" AS "ticket__p50", "b"."p50" AS "ticket_x2__p50" FROM '
    '(SELECT "region", PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "ticket_amount") AS "p50" '
    'FROM "proj"."sales"."fact_tickets" GROUP BY 1) AS "a" JOIN '
    '(SELECT "region", PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "ticket_amount" * 2) AS "p50" '
    'FROM "proj"."sales"."fact_tickets" GROUP BY 1) AS "b" ON "a"."region" = "b"."region"',
    'SELECT "a"."region" AS "region", "a"."p50" AS "ticket__p50", "a"."p90" AS "ticket__p90", '
    '"b"."customers" AS "customers__count_distinct" FROM '
    '(SELECT "region", PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "ticket_amount") AS "p50", '
    'PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY "ticket_amount") AS "p90" '
    'FROM "proj"."sales"."fact_tickets" GROUP BY 1) AS "a" JOIN '
    '(SELECT "region", COUNT(DISTINCT "customer_id") AS "customers" '
    'FROM "proj"."sales"."fact_tickets" GROUP BY 1) AS "b" ON "a"."region" = "b"."region"',
    'SELECT DISTINCT "fact"."region" AS "region", '
    'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "fact"."ticket_amount") AS "ticket__p50", '
    'PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY "fact"."ticket_amount") AS "ticket__p90" '
    'FROM "proj"."sales"."fact_tickets" AS "fact" GROUP BY 1',
)


def _percentile_build(connector: str, form: str, select_sql: str = PERCENTILE_BUILD) -> str:
    """The rendered same-database CREATE TABLE AS, or cross-database source SELECT."""
    if form == "ctas":
        return render_materialization_plan(
            MaterializationPlan(
                drop_sql='DROP TABLE IF EXISTS "aggs"."a"',
                create_sql=f'CREATE TABLE "aggs"."a"\nAS\n{select_sql}',
            ),
            target_connector=connector,
        ).statements[-1]
    return render_materialization_plan(
        MaterializationPlan(
            drop_sql=None, create_sql='CREATE TABLE "aggs"."a__staging" ("x" DOUBLE PRECISION)',
            select_sql=select_sql, column_defs=(("x", "DOUBLE PRECISION"),),
        ),
        target_connector="postgresql", source_connector=connector,
    ).select_sql


@pytest.mark.parametrize("form", ["ctas", "source_select"])
def test_spark_build_keeps_percentiles_exact(form):
    """SQLGlot alone writes Spark's approximate PERCENTILE_APPROX."""
    from decimal import Decimal

    from sqlglot import exp

    tree = sqlglot.parse_one(_percentile_build("hadoop_spark", form), read="spark")
    assert not list(tree.find_all(exp.ApproxQuantile))
    quantiles = list(tree.find_all(exp.Quantile))
    assert len(quantiles) == 2
    assert all(Decimal(q.args["quantile"].name) == Decimal("0.5") for q in quantiles)


@pytest.mark.parametrize("form", ["ctas", "source_select"])
def test_sql_server_build_refuses_aggregate_percentiles_before_execution(form):
    from shared.sqlglot_postgres_functions import PostgresFunctionUnavailable

    with pytest.raises(PostgresFunctionUnavailable, match="Median and percentile are not supported by the database"):
        _percentile_build("sqlserver", form)


@pytest.mark.parametrize("form", ["ctas", "source_select"])
def test_bigquery_build_refuses_grouped_percentiles_rather_than_approximate(form):
    from shared.sqlglot_compat import ExactQuantileUnavailable

    with pytest.raises(ExactQuantileUnavailable):
        _percentile_build("bigquery", form)


@pytest.mark.parametrize("select_sql", [PERCENTILE_BUILD, DISTINCT_PERCENTILE_BUILD])
@pytest.mark.parametrize("form", ["ctas", "source_select"])
def test_postgresql_build_keeps_the_exact_ordered_set_aggregate(form, select_sql):
    from sqlglot import exp

    tree = sqlglot.parse_one(_percentile_build("postgresql", form, select_sql), read="postgres")
    assert sum(
        isinstance(node.this, exp.PercentileCont) for node in tree.find_all(exp.WithinGroup)
    ) == 2


@pytest.mark.parametrize("form", ["ctas", "source_select"])
def test_redshift_build_refuses_percentiles_with_different_orderings_before_execution(form):
    from shared.sqlglot_postgres_functions import PostgresFunctionUnavailable

    with pytest.raises(PostgresFunctionUnavailable, match="different expressions in one query"):
        _percentile_build("redshift", form)


@pytest.mark.parametrize("form", ["ctas", "source_select"])
def test_redshift_build_refuses_percentiles_beside_a_distinct_aggregate_before_execution(form):
    from shared.sqlglot_postgres_functions import PostgresFunctionUnavailable

    with pytest.raises(PostgresFunctionUnavailable, match="distinct aggregate"):
        _percentile_build("redshift", form, DISTINCT_PERCENTILE_BUILD)


@pytest.mark.parametrize("select_sql", SHARED_ORDER_PERCENTILE_BUILDS)
@pytest.mark.parametrize("form", ["ctas", "source_select"])
def test_redshift_build_keeps_percentiles_that_share_an_ordering_per_select(form, select_sql):
    from sqlglot import exp

    tree = sqlglot.parse_one(_percentile_build("redshift", form, select_sql), read="redshift")
    assert sum(
        isinstance(node.this, exp.PercentileCont) for node in tree.find_all(exp.WithinGroup)
    ) == 2


@pytest.mark.parametrize("canonical, column, qualified", [
    ('SELECT DISTINCT "region" AS v FROM ds."Region"', "region", True),
    ('SELECT "n" FROM ds.region ORDER BY "region"', "region", True),
    # Names that already mean the column, or the query's own result.
    ('SELECT MAX("n") AS "region" FROM ds.region ORDER BY "region"', "region", False),
    ('SELECT "region" FROM ds.region AS r', "region", False),
    ('SELECT "region" FROM ds.sales', "region", False),
])
def test_bigquery_column_named_like_its_table_is_written_with_the_table(canonical, column, qualified):
    from sqlglot import exp

    from shared.connector_qualify import transpile_preview_sql

    tree = sqlglot.parse_one(transpile_preview_sql("bigquery", canonical), read="bigquery")
    found, = [node for node in tree.find_all(exp.Column) if node.name == column]
    assert bool(found.table) is qualified
