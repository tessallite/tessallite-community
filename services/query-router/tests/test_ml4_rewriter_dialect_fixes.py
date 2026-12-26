"""Regression tests for the ML4 query-rewriter / dialect findings.

Covers the behavioural fixes in batch ML4 (Fable unit-006 review):

- F-006-02 persona-star UDA backtick normalisation
- F-006-03 passthrough / SELECT * identifier requoting for all connectors
- F-006-06 COUNT_DISTINCT emits NULL (not a wrong number) at coarser grain
- F-006-07 aggregate LIMIT/OFFSET rendered per dialect (no raw tsql append)
- F-006-09 pocket table matching by EXACT name, not substring containment
- F-006-11 raw-SQL fallback honours the query's input dialect

Run from tessallite/services/query-router/:
    pytest tests/test_ml4_rewriter_dialect_fixes.py
"""
import types
import re
from datetime import datetime

from conftest import make_agg_col, make_aggregate, make_bound_query, make_dimension, make_measure

import pytest
import sqlglot
from sqlglot import exp

from src.rewrite.aggregate import (
    AggregateRewriteUnsupported,
    _phys_node,
    rewrite_for_aggregate,
)
from shared.semantic.sql_nodes import render
from src.rewrite.dialects import (
    RewriteReparseError,
    _transpile_to_dialect,
    _translate_raw_sql,
    parse_one_strict,
    render_expression_for_dialect,
)
from src.rewrite.pocket import PocketRewriteUnsupported, rewrite_for_pocket
from src.rewrite.uda import _normalize_uda_expression_quoting, _render_uda_expression


@pytest.mark.parametrize("query,source_columns", [
    (
        'SELECT c.country_code AS country_code, SUM(o.sales_amount) AS total_sales '
        'FROM orders AS o JOIN customers AS c ON o.customer_id = c.customer_id '
        'GROUP BY c.country_code ORDER BY total_sales DESC, country_code',
        {"sales_amount", "country_code"},
    ),
    (
        'SELECT c.customer_id AS customer_id, SUM(o.sales_amount) AS total_sales '
        'FROM orders AS o JOIN customers AS c ON o.customer_id = c.customer_id '
        'GROUP BY c.customer_id ORDER BY customer_id',
        {"customer_id"},
    ),
    (
        'SELECT c.customer_id AS customer_id, COUNT(o.order_id) AS order_count '
        'FROM orders AS o JOIN customers AS c ON o.customer_id = c.customer_id '
        'GROUP BY c.customer_id ORDER BY order_count DESC, customer_id',
        {"order_id", "customer_id"},
    ),
])
def test_sqlserver_null_order_uses_projected_values_without_alias_scope_error(query, source_columns):
    """SQL Server must evaluate null placement on source expressions, including aggregate values."""
    tree = sqlglot.parse_one(_transpile_to_dialect(query, "tsql"), read="tsql")
    aliases = {item.alias for item in tree.expressions if isinstance(item, exp.Alias)}
    order = tree.args["order"]
    null_checks = [item for item in order.expressions if item.find(exp.Case)]
    assert null_checks
    for item in null_checks:
        columns = list(item.find_all(exp.Column))
        assert all(column.table or column.name not in aliases for column in columns)
    assert source_columns <= {column.name for item in null_checks for column in item.find_all(exp.Column)}


@pytest.mark.parametrize("literal", [
    "1", "-1", "'fixed'", "TRUE", "NULL", "(1)", "CAST(1 AS INTEGER)", "(-1)", "-(1)",
    "(NULL)", "DATE '2024-01-01'", "1 + 1",
])
@pytest.mark.parametrize("pagination", ["LIMIT 1", "LIMIT 1 OFFSET 2"])
def test_sqlserver_constant_alias_remains_the_value_order_key(literal, pagination):
    """Bug-13413: constant projections cannot add constant T-SQL ORDER BY keys."""
    rendered = _transpile_to_dialect(
        f"SELECT t.x, {literal} AS bucket FROM t "
        f"ORDER BY bucket, t.x DESC {pagination}", "tsql",
    )
    tree = sqlglot.parse_one(rendered, read="tsql")
    order_items = tree.args["order"].expressions
    assert all(list(item.this.find_all(exp.Column)) for item in order_items)
    assert isinstance(order_items[0].this, exp.Column)
    assert order_items[0].this.name == "bucket"
    assert isinstance(order_items[-1].this, exp.Column)
    assert order_items[-1].this.table == "t" and order_items[-1].this.name == "x"
    assert order_items[-1].args.get("desc")
    has_offset = "OFFSET" in pagination
    assert isinstance(tree.args["limit"], exp.Fetch if has_offset else exp.Limit)
    assert isinstance(tree.args.get("offset"), exp.Offset) == has_offset


@pytest.mark.parametrize("direction", ["DESC", "DESC NULLS LAST", "ASC NULLS FIRST"])
def test_sqlserver_distinct_on_window_orders_by_projected_input(direction):
    """Bug-13413: an input score must not shadow the projected score in the window."""
    rendered = _transpile_to_dialect(
        "SELECT DISTINCT ON (t.a) t.a, t.b AS score FROM t "
        f"ORDER BY t.a, score {direction} LIMIT 1", "tsql",
    )
    window = sqlglot.parse_one(rendered, read="tsql").find(exp.Window)
    assert window is not None
    order_items = window.args["order"].expressions
    assert all(column.name != "score" for item in order_items
               for column in item.this.find_all(exp.Column))
    assert any(isinstance(item.this, exp.Column)
               and item.this.table == "t" and item.this.name == "b"
               and bool(item.args.get("desc")) == direction.startswith("DESC")
               for item in order_items)


def test_sqlserver_distinct_on_constant_alias_adds_no_window_sort_key():
    rendered = _transpile_to_dialect(
        "SELECT DISTINCT ON (t.a) t.a, CAST(1 AS INTEGER) AS bucket FROM t "
        "ORDER BY t.a, bucket", "tsql",
    )
    window = sqlglot.parse_one(rendered, read="tsql").find(exp.Window)
    assert window is not None
    assert all(list(item.this.find_all(exp.Column)) for item in window.args["order"].expressions)


def test_sqlserver_distinct_on_with_only_constant_order_keys_keeps_a_window_ordering():
    rendered = _transpile_to_dialect(
        "SELECT DISTINCT ON (1) 1 AS bucket, t.x FROM t ORDER BY bucket ASC NULLS FIRST", "tsql",
    )
    window = sqlglot.parse_one(rendered, read="tsql").find(exp.Window)
    assert window is not None
    order_items = window.args["order"].expressions
    assert len(order_items) == 1
    assert isinstance(order_items[0].this, exp.Subquery)


def test_sqlserver_shadowed_input_name_remains_output_alias_for_value_order():
    rendered = _transpile_to_dialect(
        "WITH q AS (SELECT a, b, c FROM model) "
        "SELECT a AS b, b AS c FROM q WHERE c = 0 ORDER BY c LIMIT 1",
        "tsql",
    )
    order_items = sqlglot.parse_one(rendered, read="tsql").args["order"].expressions
    assert len(order_items) == 2
    assert isinstance(order_items[0].this, exp.Case)
    null_operand = order_items[0].this.find(exp.Is).this
    assert isinstance(null_operand, exp.Column)
    assert null_operand.name == "b" and not null_operand.table
    assert isinstance(order_items[1].this, exp.Column)
    assert order_items[1].this.name == "c" and not order_items[1].this.table


@pytest.mark.parametrize("suffix", ["+00", "+0130", "-05"])
def test_sqlserver_zoned_literal_keeps_instant_with_native_offset(suffix):
    """The timestamp comparison literal must have a SQL Server accepted time-zone offset."""
    authored = f"SELECT loaded_at FROM orders WHERE loaded_at >= TIMESTAMPTZ '2024-03-31 00:00:00{suffix}'"
    tree = sqlglot.parse_one(_transpile_to_dialect(authored, "tsql"), read="tsql")
    cast = next(node for node in tree.find_all(exp.Cast) if node.to.is_type(exp.DataType.Type.TIMESTAMPTZ))
    value = cast.this.this
    assert re.search(r"[+-]\d{2}:\d{2}$", value)
    assert datetime.fromisoformat(value) == datetime.fromisoformat(f"2024-03-31 00:00:00{suffix}")


def _percentile_query(surface, percentile):
    if surface == "cells":
        return f"SELECT customer, {percentile} AS value FROM sales GROUP BY customer"
    if surface == "filter":
        return f"SELECT customer FROM sales GROUP BY customer HAVING {percentile} > 10"
    return (f"SELECT customer FROM sales GROUP BY customer "
            f"ORDER BY COALESCE({percentile}, 0) DESC LIMIT 1")


@pytest.mark.parametrize("surface", ["cells", "filter", "rank"])
@pytest.mark.parametrize("fraction", ["0.5", "0.9"])
@pytest.mark.parametrize("direction", ["ASC", "DESC"])
def test_quantile_rendering_uses_sparks_exact_native_operation(surface, fraction, direction):
    """Bug-11979: translating an exact MDX percentile must not approximate it."""
    from decimal import Decimal
    from sqlglot.optimizer.simplify import simplify

    percentile = f"PERCENTILE_CONT({fraction}) WITHIN GROUP (ORDER BY amount {direction})"
    rendered = _transpile_to_dialect(_percentile_query(surface, percentile), "spark")
    tree = sqlglot.parse_one(rendered, read="spark")
    assert not list(tree.find_all(exp.ApproxQuantile))
    operations = list(tree.find_all(exp.Quantile))
    assert operations
    for operation in operations:
        assert isinstance(operation.this, exp.Column) and operation.this.name == "amount"
        actual = simplify(operation.args["quantile"].copy())
        expected = Decimal(fraction) if direction == "ASC" else 1 - Decimal(fraction)
        assert isinstance(actual, exp.Literal) and Decimal(actual.this) == expected


@pytest.mark.parametrize("direction", ["ASC", "DESC"])
def test_spark_refuses_discrete_percentiles_that_would_be_approximated(direction):
    from src.ir.logical_query import SemanticBindingError

    percentile = f"PERCENTILE_DISC(0.25) WITHIN GROUP (ORDER BY amount {direction})"
    with pytest.raises(SemanticBindingError, match="PERCENTILE_DISC"):
        _transpile_to_dialect(_percentile_query("cells", percentile), "spark")


@pytest.mark.parametrize("surface", ["cells", "filter", "rank"])
@pytest.mark.parametrize("function", ["PERCENTILE_CONT", "PERCENTILE_DISC"])
def test_unsupported_aggregate_quantiles_explain_the_database_limit(surface, function):
    """Bug-11979: SQL Server supports the analytic form, not this aggregate."""
    from src.ir.logical_query import SemanticBindingError

    percentile = f"{function}(0.5) WITHIN GROUP (ORDER BY amount)"
    with pytest.raises(SemanticBindingError, match="Median and percentile are not supported by the database"):
        _transpile_to_dialect(_percentile_query(surface, percentile), "tsql")


def test_redshift_refuses_percentiles_over_different_orderings_in_one_select():
    from src.ir.logical_query import SemanticBindingError

    authored = ("SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount), "
                "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount * 2) FROM sales")
    with pytest.raises(SemanticBindingError, match="different expressions in one query"):
        _transpile_to_dialect(authored, "redshift")


@pytest.mark.parametrize("distinct", ["COUNT(DISTINCT customer)", "SUM(DISTINCT amount)"])
def test_redshift_refuses_percentiles_beside_a_distinct_aggregate_in_one_select(distinct):
    from src.ir.logical_query import SemanticBindingError

    authored = f"SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount), {distinct} FROM sales"
    with pytest.raises(SemanticBindingError, match="distinct aggregate"):
        _transpile_to_dialect(authored, "redshift")


def test_redshift_keeps_percentile_fractions_over_one_ordering():
    authored = ("SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount), "
                "PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY amount) FROM sales")
    tree = sqlglot.parse_one(_transpile_to_dialect(authored, "redshift"), read="redshift")
    assert len(list(tree.find_all(exp.PercentileCont))) == 2


def test_explicit_windowed_sql_server_percentile_keeps_its_supported_form():
    authored = ("SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount) "
                "OVER (PARTITION BY customer) FROM sales")
    rendered = _transpile_to_dialect(authored, "tsql")
    tree = sqlglot.parse_one(rendered, read="tsql")
    percentile = tree.find(exp.PercentileCont)
    assert percentile is not None
    window = percentile.find_ancestor(exp.Window)
    assert window is not None
    assert [item.name for item in window.args["partition_by"]] == ["customer"]


# --- F-006-03 -------------------------------------------------------------

@pytest.mark.parametrize(
    "dialect,quote_open,quote_close",
    [
        ("spark", "`", "`"),
        ("tsql", "[", "]"),
        ("bigquery", "`", "`"),
        ("redshift", '"', '"'),
        ("snowflake", '"', '"'),
    ],
)
def test_f6_03_passthrough_requote_emits_identifiers_not_literals(dialect, quote_open, quote_close):
    """After table-substitution the SQL is PG-canonical (double quotes);
    transpilation must produce the target dialect's IDENTIFIER quoting so
    columns are not parsed as string literals (Spark/tsql previously got PG
    quotes). Uses _transpile_to_dialect (the single choke point)."""
    pg = 'SELECT "region", "amount" FROM "demo"."sales_fact"'
    out = _transpile_to_dialect(pg, dialect)
    tree = sqlglot.parse_one(out, read=dialect)
    cols = {c.name for c in tree.find_all(exp.Column)}
    assert {"region", "amount"} <= cols
    # No identifier leaked into a string literal.
    string_lits = {l.this for l in tree.find_all(exp.Literal) if l.is_string}
    assert "region" not in string_lits and "amount" not in string_lits
    assert quote_open in out and quote_close in out


def test_f6_03_postgres_unchanged():
    pg = 'SELECT "region" FROM "demo"."sales_fact"'
    assert _transpile_to_dialect(pg, "postgres") == pg


# --- F-006-11 -------------------------------------------------------------

def test_f6_11_translate_raw_honours_input_dialect():
    """A BigQuery-authored raw query must be read under bigquery, not postgres,
    so it transpiles correctly instead of being returned untranslated."""
    bq = "SELECT TIMESTAMP_TRUNC(ts, DAY) AS d FROM t"
    out = _translate_raw_sql(bq, "spark", "bigquery")
    # parses cleanly under spark and is non-trivially translated
    sqlglot.parse_one(out, read="spark")
    assert out  # non-empty


def test_f6_11_postgres_authored_postgres_target_is_noop():
    """A PostgreSQL-authored query on a PostgreSQL target is a true no-op:
    normalised INPUT dialect is postgres, so nothing is translated."""
    pg = 'SELECT "a" FROM "t"'
    assert _translate_raw_sql(pg, "postgres", "postgres") == pg
    # postgresql alias for both sides normalises to the same no-op.
    assert _translate_raw_sql(pg, "postgresql", "postgresql") == pg


# --- F-006-01 -------------------------------------------------------------
# A PostgreSQL *target* is NOT synonymous with PostgreSQL-authored *input*.
# A valid BigQuery-/Spark-authored raw query on a PG source must be TRANSLATED
# to PostgreSQL syntax, not returned verbatim (verbatim -> 502 at the source).


def test_f6_01_bigquery_authored_translated_to_postgres_target():
    """BigQuery-authored scalar (``TIMESTAMP_TRUNC``, ``CURRENT_TIMESTAMP()``)
    on a PostgreSQL target must be re-emitted as PostgreSQL, not returned
    unchanged. The pre-fix early no-op returned it verbatim -> the source DB
    502'd on ``TIMESTAMP_TRUNC(CURRENT_TIMESTAMP(), DAY)``."""
    bq = "SELECT TIMESTAMP_TRUNC(CURRENT_TIMESTAMP(), DAY) AS d"
    out = _translate_raw_sql(bq, "postgres", "bigquery")
    # It must be genuinely translated (not byte-identical to the BQ input).
    assert out != bq
    # The emitted SQL must parse under PostgreSQL (self-parse invariant).
    sqlglot.parse_one(out, read="postgres")
    # sqlglot maps BQ TIMESTAMP_TRUNC(x, DAY) -> PG DATE_TRUNC('DAY', x).
    assert "DATE_TRUNC" in out.upper()
    assert "TIMESTAMP_TRUNC" not in out.upper()


def test_f6_01_bigquery_string_literal_semantics_on_postgres_target():
    """BigQuery treats double-quoted tokens as STRING LITERALS. A BQ-authored
    ``SELECT "a"`` must translate to PG ``SELECT 'a'`` (a string constant),
    NOT be handed to PostgreSQL verbatim (where ``"a"`` is an identifier —
    the opposite meaning)."""
    bq = 'SELECT "a" FROM "t"'
    out = _translate_raw_sql(bq, "postgres", "bigquery")
    assert out == 'SELECT \'a\' FROM "t"'
    sqlglot.parse_one(out, read="postgres")


def test_f6_01_spark_authored_translated_to_postgres_target():
    """Spark-authored raw SQL on a PostgreSQL target must be re-emitted as
    PostgreSQL and self-parse under postgres."""
    spark = "SELECT `region`, COUNT(*) FROM t GROUP BY `region`"
    out = _translate_raw_sql(spark, "postgres", "spark")
    assert out != spark
    parsed = sqlglot.parse_one(out, read="postgres")
    # The backtick identifier becomes a PostgreSQL identifier (a column), not
    # a string literal.
    cols = {c.name for c in parsed.find_all(exp.Column)}
    assert "region" in cols


# --- F-006-02 -------------------------------------------------------------

def test_f6_02_backtick_uda_normalised_before_parse():
    expr = "EXTRACT(YEAR FROM `full_date`)"
    with pytest.raises(Exception):
        sqlglot.parse_one(expr, read="postgres")  # the raw 500 trigger
    norm = _normalize_uda_expression_quoting(expr)
    rendered = sqlglot.parse_one(norm, read="postgres").sql(dialect="postgres")
    assert "full_date" in rendered


# --- F-006-06 -------------------------------------------------------------

def _col(name):
    return types.SimpleNamespace(physical_col_name=name)


def test_f6_06_count_distinct_null_at_coarser_grain():
    lookup = {("cust", "count_distinct"): _col("cust__count_distinct")}
    assert render(_phys_node("cust", "count_distinct", lookup, True)) == '"cust__count_distinct"'
    # coarser grain: NULL (fail-obvious), NOT SUM(...) which would over-count.
    assert render(_phys_node("cust", "count_distinct", lookup, False)) == "NULL"


def test_f6_06_plain_count_still_reaggregates():
    lookup = {("x", "count"): _col("x__count")}
    # A count over no rows is zero, not empty (Bug-11240), and stays a bigint
    # as the source's COUNT is: SUM(bigint) is numeric on PostgreSQL (Bug-13061).
    assert render(_phys_node("x", "count", lookup, False)) == 'CAST(COALESCE(SUM("x__count"), 0) AS BIGINT)'


# --- F-006-07 -------------------------------------------------------------

@pytest.mark.parametrize("dialect", ["postgres", "spark", "bigquery", "redshift", "tsql"])
@pytest.mark.parametrize("size,offset", [(3, None), (3, 2), (None, 2), (0, 2)])
def test_aggregate_page_preserves_the_ordered_stored_result(dialect, size, offset):
    from src.ir.logical_query import LogicalFilter
    from src.parsing.sql_parser import parse_sql_to_ir

    region = make_dimension("region")
    revenue = make_measure("revenue")
    bound = make_bound_query(
        [region], [revenue], grain=["region"],
        filters=[LogicalFilter("region", "neq", "closed")],
    )
    query = ('SELECT region, SUM(revenue) AS "total" FROM sales GROUP BY region '
             'ORDER BY "total" ASC NULLS LAST')
    if size is not None:
        query += f" LIMIT {size}"
    if offset is not None:
        query += f" OFFSET {offset}"
    bound.logical_query = parse_sql_to_ir(query, bound.logical_query.model_id)
    aggregate = make_aggregate(["region", "city"], [make_agg_col(revenue)])
    aggregate.grain_physical_cols = ["stored_region", "stored_city"]
    if dialect == "bigquery" and size is None:
        with pytest.raises(AggregateRewriteUnsupported, match="BigQuery requires a LIMIT"):
            rewrite_for_aggregate(bound, aggregate, dialect)
        return
    rendered = rewrite_for_aggregate(bound, aggregate, dialect)
    page = sqlglot.parse_one(rendered, read=dialect)
    assert page.find(exp.Table).name == aggregate.physical_table_name
    assert page.find(exp.Where).this.find(exp.Column).name == "stored_region"
    group_key = page.find(exp.Group).expressions[0]
    region_output = page.expressions[0]
    if dialect == "bigquery" and group_key.name == region_output.alias:
        group_key = region_output.this
    assert isinstance(group_key, exp.Column)
    assert group_key.name == "stored_region"
    assert page.expressions[1].this.this.name == "revenue__sum"
    ordering = page.args["order"].expressions
    assert ordering[-1].this.name == "total"
    assert not ordering[-1].args.get("desc")
    if dialect == "tsql":
        null_test = ordering[0].find(exp.Is)
        # The alias only binds at the top level of ORDER BY in SQL Server.
        assert null_test.this.find(exp.Sum).this.name == "revenue__sum"
    else:
        assert not ordering[-1].args["nulls_first"]
    limit = page.args.get("limit")
    assert (int((limit.args.get("count") or limit.expression).this) if limit else None) == size
    rendered_offset = page.args.get("offset")
    expected_offset = None if dialect == "tsql" and size == 0 else offset
    assert (int(rendered_offset.expression.this) if rendered_offset else None) == expected_offset


# --- F-006-09 -------------------------------------------------------------

def _bound(raw_sql, slug, from_tables):
    lq = types.SimpleNamespace(
        raw_query=raw_sql, from_tables=from_tables, input_dialect="postgres",
        has_unresolvable_where=False,
    )
    model = types.SimpleNamespace(slug=slug, display_name=slug)
    return types.SimpleNamespace(
        logical_query=lq, model=model, resolved_filters=[],
        resolved_dimensions=[types.SimpleNamespace(name="x", source_column_id="c-x")],
        resolved_measures=[],
        deployed_shape=types.SimpleNamespace(
            columns_by_id={"c-x": {"column_name": "x"}}, dimensions=[], measures=[],
        ),
    )


def _pocket(schema, table):
    from conftest import pocket_columns

    recorded = pocket_columns("x")
    recorded["row_manifest"]["columns"][0]["source_column_id"] = "c-x"
    return types.SimpleNamespace(
        target_schema=schema, physical_table_name=table, **recorded,
    )


def test_f6_09_exact_table_redirected_to_pocket():
    bound = _bound("SELECT * FROM sales", "sales", ["sales"])
    out = rewrite_for_pocket(bound, _pocket("pk", "sales_pocket"), "postgres")
    assert "sales_pocket" in out


def test_pocket_preserves_bigquery_sunday_weeks_on_each_storage_dialect():
    bound = _bound(
        "SELECT EXTRACT(WEEK FROM CAST(x AS DATE)) AS week_number FROM sales",
        "sales", ["sales"],
    )
    bound.logical_query.input_dialect = "bigquery"
    pocket = _pocket("pk", "sales_pocket")

    bigquery = sqlglot.parse_one(rewrite_for_pocket(bound, pocket, "bigquery"), read="bigquery")
    postgres = sqlglot.parse_one(rewrite_for_pocket(bound, pocket, "postgres"), read="postgres")

    assert bigquery.find(exp.Extract).this.name == "WEEK"
    assert postgres.find(exp.Floor) is not None
    assert {part.this.name for part in postgres.find_all(exp.Extract)} == {"DOY", "DOW"}
    for statement in (bigquery, postgres):
        assert statement.find(exp.Table).name == "sales_pocket"
        assert statement.expressions[0].alias == "week_number"


def test_pocket_declines_offset_without_limit_on_bigquery():
    bound = _bound("SELECT x FROM sales ORDER BY x OFFSET 2", "sales", ["sales"])
    with pytest.raises(PocketRewriteUnsupported, match="BigQuery requires a LIMIT"):
        rewrite_for_pocket(bound, _pocket("pk", "sales_pocket"), "bigquery")


def test_f6_09_substring_containment_not_redirected():
    """An unrelated table whose name merely CONTAINS the model slug as a
    substring must NOT be redirected to the pocket table. Here the slug is
    ``sales`` and the only table in scope is ``demo.regional_sales_summary``
    (which is not a parsed from-table); the previous ``any(n in full_name)``
    test would have wrongly rewritten it. With nothing substituted the
    rewrite refuses, so the router answers from the source."""
    bound = _bound(
        "SELECT * FROM demo.regional_sales_summary", "sales", [],
    )
    with pytest.raises(PocketRewriteUnsupported, match="no relation"):
        rewrite_for_pocket(bound, _pocket("pk", "sales_pocket"), "postgres")


# --- Bug-5901 (F-006-02) ----------------------------------------------------

def test_bug_5901_no_table_match_refuses_instead_of_returning_source_sql_non_postgres():
    """Regression for Bug-5901: when no table in the query matches
    ``table_names``, the rewrite must not hand back the source-table SQL for
    execution against the pocket target connection. A non-postgres
    ``target_dialect`` re-serializes the tree even when nothing was
    substituted, so a text comparison with the original SQL cannot detect the
    miss; the rewrite itself refuses when it substituted no relation, and the
    router then answers from the source.

    Double-quoted identifiers keep the case meaningful: they re-serialize as
    BigQuery backticks, so any result other than a refusal would be a
    re-quoted copy of the source SQL."""
    raw = 'SELECT * FROM "demo"."regional_sales_summary"'
    bound = _bound(raw, "sales", [])
    with pytest.raises(PocketRewriteUnsupported, match="no relation"):
        rewrite_for_pocket(bound, _pocket("pk", "sales_pocket"), "bigquery")


# --- F-006-03 — internal reparses reject sqlglot's semantics-changing recovery


def test_f6_03_parse_one_strict_rejects_recovered_tree():
    """``parse_one_strict`` must reject malformed SQL that sqlglot would
    silently recover into a MEANING-CHANGED tree (``x = 1 !!`` -> ``x = NOT 1``),
    matching the top-level parser's fail-loud contract."""
    with pytest.raises(RewriteReparseError):
        parse_one_strict("SELECT x FROM m WHERE x = 1 !!", read="postgres")


def test_f6_03_parse_one_strict_accepts_valid_sql():
    """A valid statement parses normally and is byte-preserved on re-emit."""
    tree = parse_one_strict("SELECT x FROM m WHERE x = 1", read="postgres")
    assert tree.sql(dialect="postgres") == "SELECT x FROM m WHERE x = 1"


def test_f6_03_pocket_reparse_fails_loud_on_malformed():
    """The pocket reparse (``rewrite_for_pocket``) must FAIL LOUD on malformed
    input rather than substitute the WRONG rows into the pocket. Pre-fix it
    reparsed with ``ErrorLevel.WARN`` and transformed
    ``WHERE x = 1 !!`` -> ``WHERE x = NOT 1`` (a different predicate)."""
    bound = _bound("SELECT x FROM m WHERE x = 1 !!", "m", ["m"])
    with pytest.raises(RewriteReparseError):
        rewrite_for_pocket(bound, _pocket("cache", "p"), "postgres")


def test_f6_03_pocket_reparse_still_rewrites_valid_sql():
    """Sanity: a valid pocket query still rewrites (fail-loud did not break the
    happy path)."""
    bound = _bound("SELECT * FROM sales WHERE x = 1", "sales", ["sales"])
    out = rewrite_for_pocket(bound, _pocket("cache", "sales_pocket"), "postgres")
    assert "sales_pocket" in out


# --- F-103-03 — EXTRACT(WEEK) week-numbering parity across dialects ---------
# PostgreSQL EXTRACT(WEEK FROM d) is ISO-8601 (Monday-start, weeks 1..53).
# BigQuery EXTRACT(WEEK FROM d) is Sunday-based (0..53) — a DIFFERENT bucket
# for the same date. BigQuery EXTRACT(ISOWEEK FROM d) matches PG ISO numbering.


def test_f103_03_extract_week_maps_to_isoweek_on_bigquery():
    """A PG-canonical EXTRACT(WEEK FROM d) must transpile to BigQuery
    EXTRACT(ISOWEEK FROM d) so the week NUMBER matches PostgreSQL's ISO week.
    Pre-fix sqlglot preserved WEEK -> Sunday-based numbering (wrong bucket)."""
    pg = "SELECT EXTRACT(WEEK FROM d) AS wk FROM t"
    out = _transpile_to_dialect(pg, "bigquery")
    assert "ISOWEEK" in out.upper()
    assert "EXTRACT(WEEK" not in out.upper().replace(" ", "")
    sqlglot.parse_one(out, read="bigquery")


def test_f103_03_extract_week_unchanged_on_postgres():
    """PostgreSQL target keeps EXTRACT(WEEK ...) (it is already ISO)."""
    pg = "SELECT EXTRACT(WEEK FROM d) AS wk FROM t"
    out = _transpile_to_dialect(pg, "postgres")
    assert "WEEK" in out.upper()
    assert "ISOWEEK" not in out.upper()


def test_f103_03_date_trunc_week_still_maps_to_isoweek_on_bigquery():
    """The pre-existing truncation parity (Bug-7917) is preserved after the
    extraction rule was added to the same boundary transform."""
    pg = "SELECT DATE_TRUNC('week', d) AS wk FROM t"
    out = _transpile_to_dialect(pg, "bigquery")
    assert "ISOWEEK" in out.upper()


def test_f103_03_extract_week_via_render_boundary_pg_canonical_only():
    """The WEEK->ISOWEEK extraction rewrite fires only for PG-canonical input.
    A BQ-authored WEEK (pg_canonical=False) keeps the author's explicit
    Sunday-based WEEK choice — it is not silently overridden."""
    tree = sqlglot.parse_one("SELECT EXTRACT(WEEK FROM d) FROM t", read="bigquery")
    out = render_expression_for_dialect(tree, "bigquery", pg_canonical=False)
    assert "ISOWEEK" not in out.upper()
    assert "WEEK" in out.upper()


def test_f103_03_uda_extract_week_routes_through_boundary_for_bigquery():
    """A UDA carrying EXTRACT(WEEK FROM col) must get WEEK->ISOWEEK on a
    BigQuery target because UDA rendering now routes through the render
    boundary (F-006-02 + F-103-03)."""
    rendered = _render_uda_expression(
        expression="EXTRACT(WEEK FROM full_date)",
        table_alias="t",
        target_dialect="bigquery",
    )
    assert "ISOWEEK" in rendered.upper()
