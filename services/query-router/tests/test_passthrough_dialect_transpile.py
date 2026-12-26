"""Regression tests for Bug-5339 / Bug-5340 — passthrough dialect transpile.

A free-form / passthrough query routed through ``rewrite_for_source`` →
``_substitute_table_names`` is kept PostgreSQL-canonical until the SINGLE
sqlglot transpile boundary (``_requote_identifiers_for_dialect``). Previously
the FROM table was pre-quoted in the *target* dialect (BigQuery backticks)
before transpile, mixing backtick-quoted tables with double-quoted columns. The
resulting statement could not be parsed as ``read="postgres"``, so the requote
helper fell back to a conservative regex that re-quotes identifiers but CANNOT
rewrite dialect-specific function syntax. PostgreSQL ``DATE_TRUNC('month', col)``
therefore reached BigQuery un-transpiled (HTTP 400 invalidQuery) — Bug-5339 —
and the KPI preview sparkline (Bug-5340) sent the same query through the same
path and silently rendered empty.

These tests pin:
1. A passthrough ``DATE_TRUNC`` query transpiles to the correct per-dialect
   function form with native identifier quoting (BigQuery ``TIMESTAMP_TRUNC``).
2. The same input against a PostgreSQL target is unchanged (no-regression).
3. The substituted statement parses as ``read="postgres"`` (proving the single
   transpile boundary runs, not the regex fallback).

The offline scaffold (FakeDB, ``_bound``, ``_fact_db``) is reused from the
golden render harness, whose physical fact table is ``demo.sales``.
"""
from __future__ import annotations

import sqlite3

import sqlglot
import pytest
from sqlglot.dialects.bigquery import BigQuery

from conftest import attach_fixture_deployed_shape

import test_render_golden as G
from src.rewrite.query_rewriter import rewrite_for_source
from src.rewrite.source_sql import _substitute_table_names
from label_ids import label_id


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_substitution_preserves_full_source_namespace_and_alias(fallback):
    """Bug-12989: database.schema.table survives both AST replacements."""
    from unittest.mock import AsyncMock, patch
    from src.rewrite.source_sql import _build_no_columns_sql

    bound = G._bound(
        measures=[], from_tables=[G.MODEL_SLUG],
        raw_query="SELECT g.region FROM golden AS g",
    )
    db = G._fact_db()
    db.tables[0].physical_name = "SourceDB.demo.sales"
    G._attach_deployed_shape(bound, db)
    if fallback:
        # Isolate the existing fallback, whose namespace contract is identical.
        with patch(
            "src.rewrite.source_sql._load_model_graph",
            AsyncMock(side_effect=RuntimeError("unavailable population graph")),
        ):
            sql = await _build_no_columns_sql(bound, db, "snowflake")
    else:
        sql = await _substitute_table_names(bound, db, connector="snowflake")
    assert sql is not None
    table = next(sqlglot.parse_one(sql, read="snowflake").find_all(sqlglot.exp.Table))
    assert (table.catalog, table.db, table.name, table.alias) == (
        "SourceDB", "demo", "sales", "g",
    )


@pytest.mark.asyncio
async def test_no_column_statement_reaches_the_source_only_translated():
    """Bug-14110: a statement over the model is refused when its source tables
    cannot be resolved, never sent with the model name in it; a statement that
    reads no relation is translated from its input dialect."""
    from unittest.mock import AsyncMock, patch
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.source_sql import _build_no_columns_sql

    db = G._fact_db()
    over_model = G._bound(
        measures=[], from_tables=[G.MODEL_SLUG], raw_query="SELECT 1 AS one FROM golden",
    )
    G._attach_deployed_shape(over_model, db)
    with patch(
        "src.rewrite.snapshot_graph_resolvers.resolve_base_table",
        AsyncMock(side_effect=RuntimeError("model graph unavailable")),
    ):
        with pytest.raises(SemanticBindingError, match="source tables could not be resolved"):
            await _build_no_columns_sql(over_model, db, "snowflake")

    relation_free = G._bound(
        measures=[], raw_query="SELECT 'it\\'s' AS note", input_dialect="bigquery",
    )
    G._attach_deployed_shape(relation_free, db)
    sql = await _build_no_columns_sql(relation_free, db, "postgres")
    assert sqlglot.parse_one(sql, read="postgres").selects[0].unalias().to_py() == "it's"


def _substitution_fixture(joined):
    db = G._persona_star_join_db(population_defining=True)
    if not joined:
        db.tables = db.tables[:1]
        db.joins = []
    connection = sqlite3.connect(":memory:")
    connection.execute("ATTACH DATABASE ':memory:' AS demo")
    connection.execute("CREATE TABLE demo.sales (region TEXT, country_id INTEGER)")
    # Duplicate names carry different values: accidental joined projection must
    # neither widen the schema nor change which column an outer reference reads.
    connection.execute("CREATE TABLE demo.country (id INTEGER, region TEXT)")
    connection.executemany("INSERT INTO demo.sales VALUES (?, ?)", [("EU", 1), ("NA", 99)])
    connection.execute("INSERT INTO demo.country VALUES (1, 'dimension')")
    return db, connection


@pytest.mark.asyncio
@pytest.mark.parametrize("joined", [False, True])
@pytest.mark.parametrize("raw,expected", [
    ("SELECT * FROM (SELECT g.region FROM golden AS g) AS q", [("EU",), ("NA",)]),
    ("SELECT g.region FROM golden AS g WHERE EXISTS "
     "(SELECT * FROM demo.country AS d WHERE d.id = g.country_id)", [("EU",)]),
    ("WITH other AS (SELECT * FROM demo.country) "
     "SELECT g.region FROM golden AS g", [("EU",), ("NA",)]),
    ("SELECT x.*, g.region FROM golden AS g CROSS JOIN (SELECT 7 AS n) AS x",
     [(7, "EU"), (7, "NA")]),
])
async def test_substitution_ignores_unrelated_projection_stars(joined, raw, expected):
    """F1 / Bug-12244: only a star reading the model can trigger its closure."""
    bound = G._bound(measures=[], from_tables=[G.MODEL_SLUG], raw_query=raw)
    db, connection = _substitution_fixture(joined)
    try:
        G._attach_deployed_shape(bound, db)
        sql = await _substitute_table_names(bound, db)
        assert sql is not None
        tree = sqlglot.parse_one(sql, read="postgres")
        assert all(
            join.kind != "INNER" for join in tree.find_all(sqlglot.exp.Join)
        )
        sales = next(table for table in tree.find_all(sqlglot.exp.Table) if table.name == "sales")
        assert sales.alias == "g"  # The existing direct substitution was retained.
        assert connection.execute(sql).fetchall() == expected
    finally:
        connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("joined", [False, True])
@pytest.mark.parametrize("projection", ["*", "g.*"])
async def test_population_substitution_preserves_anchor_outputs(joined, projection):
    """F1 / Bug-12244: nested model stars keep rows and unique anchor columns."""
    raw = f"SELECT q.* FROM (SELECT {projection} FROM golden AS g) AS q"
    bound = G._bound(measures=[], from_tables=[G.MODEL_SLUG], raw_query=raw)
    db, connection = _substitution_fixture(joined)
    try:
        G._attach_deployed_shape(bound, db)
        sql = await _substitute_table_names(bound, db)
        assert sql is not None
        cursor = connection.execute(sql)
        assert [column[0] for column in cursor.description] == ["region", "country_id"]
        assert cursor.fetchall() == ([("EU", 1)] if joined else [("EU", 1), ("NA", 99)])
    finally:
        connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("projection", ["m.*", "*"])
@pytest.mark.parametrize("other_source", ["golden", "demo.country"])
async def test_population_substitution_wraps_only_the_star_owner(projection, other_source):
    """F1 / Bug-12244: m.* cannot change a second model occurrence's schema."""
    other_key = "country_id" if other_source == "golden" else "id"
    raw = (f"SELECT {projection} FROM golden AS m JOIN {other_source} AS n "
           f"ON m.country_id = n.{other_key}")
    bound = G._bound(measures=[], from_tables=[G.MODEL_SLUG], raw_query=raw)
    db, connection = _substitution_fixture(True)
    try:
        G._attach_deployed_shape(bound, db)
        sql = await _substitute_table_names(bound, db)
        assert sql is not None
        tree = sqlglot.parse_one(sql, read="postgres")
        if projection == "m.*" or other_source != "golden":
            assert any(table.alias == "n" for table in tree.find_all(sqlglot.exp.Table))
        cursor = connection.execute(sql)
        names, row = ["region", "country_id"], ("EU", 1)
        if projection == "*":
            names += ["region", "country_id"] if other_source == "golden" else ["id", "region"]
            row += ("EU", 1) if other_source == "golden" else (1, "dimension")
        assert [column[0] for column in cursor.description] == names
        assert cursor.fetchall() == [row]
    finally:
        connection.close()


# Free-form passthrough query authored in PostgreSQL-canonical form: PG
# DATE_TRUNC('month', col) with ANSI double-quoted identifiers, against the
# model slug "golden" (substituted to physical demo.sales).
_DATE_TRUNC_RAW = (
    "SELECT DATE_TRUNC('month', \"order_date\") AS period, COUNT(*) AS n "
    "FROM golden GROUP BY DATE_TRUNC('month', \"order_date\")"
)


def _passthrough_bound():
    return G._bound(
        measures=[], dimensions=[], grain=[],
        from_tables=[G.MODEL_SLUG], raw_query=_DATE_TRUNC_RAW,
        has_passthrough_expressions=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("input_dialect", ["postgres", "bigquery"])
@pytest.mark.parametrize("canonical_model_expression", [False, True])
async def test_foreign_model_star_preserves_the_authors_week_semantics(input_dialect, canonical_model_expression):
    """Bug-11986/7917: canonical inner and authored outer weeks keep their meaning."""
    region = G._dim("region", source_column_id=label_id("c-region"))
    dimensions, udas = [region], []
    if canonical_model_expression:
        udas.append(G._uda(label_id("uda-week"), "model_week", label_id("t-fact"),
                           "DATE_TRUNC('week', DATE '2026-01-04')", output_data_type="date"))
        dimensions.append(G._dim("model_week", user_defined_attribute_id=label_id("uda-week")))
    authored = ("DATE_TRUNC('week', DATE '2026-01-04')" if input_dialect == "postgres" else
                "DATE_TRUNC(DATE '2026-01-04', WEEK)")
    bound = G._bound(measures=[], dimensions=dimensions, grain=[], select_star=True,
                     has_passthrough_expressions=True, from_tables=[G.MODEL_SLUG],
                     raw_query=f"SELECT *, {authored} AS week_start FROM golden")
    bound.logical_query.input_dialect = input_dialect
    db = G._fact_db(dimensions=dimensions, udas=udas)
    await attach_fixture_deployed_shape(bound, db)
    rendered = await rewrite_for_source(bound, db, target_dialect="bigquery")
    tree = sqlglot.parse_one(rendered, read="bigquery")
    projection = next(item for item in tree.expressions if item.alias == "week_start")
    trunc = projection.find(sqlglot.exp.DateTrunc, sqlglot.exp.TimestampTrunc)
    assert trunc is not None
    assert trunc.args["unit"].name.upper() == ("ISOWEEK" if input_dialect == "postgres" else "WEEK")
    if canonical_model_expression:
        model_units = {
            trunc.args["unit"].name.upper()
            for item in tree.find_all(sqlglot.exp.Alias) if item.alias == "model_week"
            if (trunc := item.find(sqlglot.exp.DateTrunc, sqlglot.exp.TimestampTrunc)) is not None
        }
        assert model_units == {"ISOWEEK"}
    assert not any(isinstance(item, sqlglot.exp.Star) for item in tree.expressions)


@pytest.mark.asyncio
async def test_passthrough_date_trunc_transpiles_for_bigquery():
    """Bug-5339: PG DATE_TRUNC must become BigQuery TIMESTAMP_TRUNC(col, MONTH)
    with backtick identifiers — produced by sqlglot, not the regex fallback."""
    bq = _passthrough_bound()
    db = G._fact_db()
    await attach_fixture_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect="bigquery")

    # Correct BigQuery TRUNC form: function name + opposite argument order.
    assert "TIMESTAMP_TRUNC(" in sql, sql
    assert "MONTH" in sql, sql
    # PG DATE_TRUNC must NOT survive untouched (the regex-fallback symptom).
    assert "DATE_TRUNC('month'" not in sql, sql
    # BigQuery identifier quoting: backticks, never ANSI double quotes for idents.
    assert "`order_date`" in sql, sql
    assert "`demo`.`sales`" in sql, sql
    assert '"order_date"' not in sql, sql
    # The emission must re-parse cleanly in its own dialect.
    assert sqlglot.parse_one(sql, read="bigquery") is not None


@pytest.mark.asyncio
async def test_passthrough_date_trunc_unchanged_for_postgres():
    """No-regression pin: a PostgreSQL target keeps the statement PG-canonical
    (only the FROM table is substituted to its physical reference)."""
    bq = _passthrough_bound()
    db = G._fact_db()
    await attach_fixture_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect="postgres")

    # Bug-7915: AST-based table substitution normalizes unit casing
    # ('month' -> 'MONTH') via the sqlglot round-trip. Both forms are
    # valid PG SQL; the semantic is identical.
    assert '"demo"."sales"' in sql, f"Table not substituted: {sql}"
    assert '"order_date"' in sql, f"Column ident missing: {sql}"
    assert "DATE_TRUNC(" in sql, f"DATE_TRUNC missing: {sql}"
    assert "COUNT(*)" in sql, f"COUNT(*) missing: {sql}"
    assert "GROUP BY" in sql, f"GROUP BY missing: {sql}"
    # Must NOT contain backticks (PG target).
    assert "`" not in sql, f"Backticks leaked into PG output: {sql}"


@pytest.mark.asyncio
async def test_substituted_statement_parses_as_postgres():
    """Prove the single transpile boundary runs (no regex fallback): the
    table-substituted statement must parse as ``read="postgres"``. If it did
    not, the requote helper would silently regex-fallback and leave dialect
    function syntax un-transpiled (the Bug-5339 root cause)."""
    bq = _passthrough_bound()
    db = G._fact_db()
    # The bigquery connector exercises the requote-for-dialect path; assert the
    # PG-canonical substitution it produces upstream parses as postgres.
    await attach_fixture_deployed_shape(bq, db)
    substituted = await _substitute_table_names(bq, db, connector="postgresql")
    assert substituted is not None
    # PG-canonical: physical table double-quoted, no backticks anywhere.
    assert '"demo"."sales"' in substituted, substituted
    assert "`" not in substituted, substituted
    # The crux: parses cleanly as postgres -> the downstream transpile runs.
    assert sqlglot.parse_one(substituted, read="postgres") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dialect,trunc_fragment,open_quote",
    [
        ("bigquery", "TIMESTAMP_TRUNC(", "`"),
        ("spark", "`", "`"),
        ("tsql", "DATETRUNC(", "["),
    ],
)
async def test_passthrough_no_regression_across_dialects(
    dialect, trunc_fragment, open_quote,
):
    """Every non-PG passthrough target transpiles via sqlglot (native quoting
    + dialect function syntax), never returns raw PG-canonical SQL."""
    bq = _passthrough_bound()
    db = G._fact_db()
    await attach_fixture_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect=dialect)
    assert trunc_fragment in sql, sql
    assert open_quote in sql, sql
    # ANSI double-quoted identifiers must not leak into a backtick/bracket dialect.
    assert '"order_date"' not in sql, sql
    assert sqlglot.parse_one(sql, read=dialect) is not None


# --- Bug-6035: passthrough AUTHORED in BigQuery syntax against a BigQuery model.
# The prior helpers hardcoded read="postgres"; a BQ-authored passthrough
# (backtick identifiers + BQ-native TIMESTAMP_TRUNC(col, MONTH)) does not parse
# under postgres, so the requote helper dropped to a regex that re-quotes
# identifiers but CANNOT transpile/validate dialect FUNCTION syntax. Threading
# input_dialect through the read ladder parses it under bigquery first.
_BQ_AUTHORED_RAW = (
    "SELECT `region`, TIMESTAMP_TRUNC(`order_date`, MONTH) AS period "
    "FROM golden WHERE `region` = 'EMEA' GROUP BY `region`, "
    "TIMESTAMP_TRUNC(`order_date`, MONTH)"
)


def _bq_authored_bound():
    return G._bound(
        measures=[], dimensions=[], grain=[],
        from_tables=[G.MODEL_SLUG], raw_query=_BQ_AUTHORED_RAW,
        has_passthrough_expressions=True,
        input_dialect="bigquery",
    )


@pytest.mark.asyncio
async def test_bigquery_authored_passthrough_transpiles_cleanly():
    """Bug-6035: a BigQuery-authored passthrough must emit valid BigQuery SQL —
    physical table substituted, BQ-native function preserved, and the whole
    statement re-parses as bigquery (proving the sqlglot boundary ran, not the
    lossy regex fallback that would have surfaced the un-validated form)."""
    bq = _bq_authored_bound()
    db = G._fact_db()
    await attach_fixture_deployed_shape(bq, db)
    sql = await rewrite_for_source(bq, db, target_dialect="bigquery")

    # Physical table substituted with BigQuery backtick quoting.
    assert "`demo`.`sales`" in sql, sql
    # BQ-native TIMESTAMP_TRUNC(col, MONTH) preserved (arg order + bare keyword).
    assert "TIMESTAMP_TRUNC(" in sql, sql
    assert "MONTH" in sql, sql
    # No ANSI double-quoted identifiers leaked into the BigQuery output.
    assert '"' not in sql, sql
    # The crux: emission re-parses cleanly in its own dialect.
    assert sqlglot.parse_one(sql, read="bigquery") is not None


def test_requote_ladder_honours_input_dialect_known_sql():
    """Unit pin on the transpile boundary: a BQ-authored raw statement
    transpiles to KNOWN BigQuery through _translate_raw_sql. A PG-authored
    statement goes through _transpile_to_dialect."""
    from src.rewrite.dialects import _translate_raw_sql, _transpile_to_dialect

    # BQ-authored input: _translate_raw_sql honours the BQ read dialect.
    bq_authored = (
        "SELECT `region`, TIMESTAMP_TRUNC(`order_ts`, MONTH) AS m "
        "FROM `phys_ds`.`phys_fact` WHERE `region` = 'EMEA'"
    )
    out = _translate_raw_sql(bq_authored, "bigquery", "bigquery")
    assert "`region`" in out, out
    assert "TIMESTAMP_TRUNC" in out, out

    # PG-authored input: _transpile_to_dialect converts correctly.
    pg = 'SELECT DATE_TRUNC(\'month\', "d") AS p FROM "s"."t"'
    out2 = _transpile_to_dialect(pg, "bigquery")
    assert "TIMESTAMP_TRUNC(`d`, MONTH) AS p FROM `s`.`t`" in out2, out2


def test_bug_7012_unparseable_sql_raises_passthrough_error():
    """Bug-7012: when sqlglot cannot parse the SQL, the function must raise
    PassthroughTranspileError instead of attempting a regex requote.  A regex
    cannot disambiguate identifiers from string literals on BigQuery without
    silently corrupting results in both directions."""
    import pytest
    from src.rewrite.dialects import (
        _requote_identifiers_for_bigquery,
        PassthroughTranspileError,
    )
    # MATCHES keyword causes sqlglot ParseError on all dialects.
    unparseable = (
        'SELECT "col_a" FROM "schema"."tbl" '
        'WHERE status IN ("active","closed") '
        'AND col MATCHES "pattern"'
    )
    with pytest.raises(PassthroughTranspileError):
        _requote_identifiers_for_bigquery(unparseable)


def test_bug_7012_values_unparseable_raises():
    """Bug-7012: VALUES with unparseable syntax raises, not silently requotes."""
    import pytest
    from src.rewrite.dialects import (
        _requote_identifiers_for_bigquery,
        PassthroughTranspileError,
    )
    unparseable = 'INSERT INTO "schema"."tbl" VALUES ("active","closed") MATCHES x'
    with pytest.raises(PassthroughTranspileError):
        _requote_identifiers_for_bigquery(unparseable)


def test_bug_7012_function_args_unparseable_raises():
    """Bug-7012: function args with unparseable syntax raises."""
    import pytest
    from src.rewrite.dialects import (
        _requote_identifiers_for_bigquery,
        PassthroughTranspileError,
    )
    unparseable = 'SELECT col FROM "s"."t" WHERE fn("active","closed") MATCHES x'
    with pytest.raises(PassthroughTranspileError):
        _requote_identifiers_for_bigquery(unparseable)


def test_bug_7012_match_recognize_unparseable_raises():
    """Bug-7012 Codex gate repro: MATCH_RECOGNIZE with internal clauses is
    unparseable by sqlglot and must raise PassthroughTranspileError, not
    silently return a query where double-quoted tokens may be corrupted."""
    import pytest
    from src.rewrite.dialects import (
        _requote_identifiers_for_bigquery,
        PassthroughTranspileError,
    )
    # MATCH_RECOGNIZE with PARTITION BY + MEASURES is genuinely unparseable
    # by sqlglot under both postgres and bigquery read dialects.
    unparseable = (
        'SELECT "first_status" FROM "s"."t" '
        'MATCH_RECOGNIZE (PARTITION BY "x" ORDER BY ts '
        'MEASURES "first_status" AS "fs")'
    )
    with pytest.raises(PassthroughTranspileError):
        _requote_identifiers_for_bigquery(unparseable)


def test_bug_7012_parseable_sql_still_works():
    """Bug-7012: SQL that sqlglot CAN parse must still be correctly transpiled
    to BigQuery (the happy path is unchanged)."""
    from src.rewrite.dialects import _requote_identifiers_for_bigquery
    # Standard SQL that sqlglot parses successfully.
    parseable = 'SELECT "col_a" FROM "schema"."tbl" WHERE "status" = \'active\''
    result = _requote_identifiers_for_bigquery(parseable)
    # sqlglot AST path: identifiers become backticks, string stays single-quoted.
    assert '`col_a`' in result, f"identifier not backtick-quoted: {result}"
    assert '`schema`' in result, f"schema not backtick-quoted: {result}"
    assert '`tbl`' in result, f"table not backtick-quoted: {result}"
    assert "'active'" in result, f"string literal corrupted: {result}"


class _GoogleSQLReader(BigQuery):
    class Tokenizer(BigQuery.Tokenizer):
        # Use GoogleSQL's lexical rule independently of the product renderer.
        IDENTIFIER_ESCAPES = ["\\"]


@pytest.mark.parametrize("name", ["folder\\", "nested\\`name", r"label\n"])
def test_bigquery_transpile_preserves_alias_and_following_value(name):
    from shared.connector_qualify import quote_literal, safe_ident
    from shared.source_executor import _parse_source_statement
    from src.rewrite.dialects import _transpile_to_dialect

    value = "That folder's `caption`\\"
    canonical = f"SELECT 1 AS {safe_ident(name)}, {quote_literal('postgresql', value)}"
    rendered = _transpile_to_dialect(canonical, "bigquery")
    _parse_source_statement("bigquery", rendered)
    statement, = sqlglot.parse(rendered, read=_GoogleSQLReader)
    first, second = statement.expressions
    assert first.alias == name
    assert isinstance(second, sqlglot.exp.Literal) and second.this == value


def test_bug_7012_value_position_literal_via_sqlglot_correct():
    """Bug-7012: parseable SQL with a double-quoted identifier after = is
    correctly handled by sqlglot (it knows "active" after = is a column
    reference in PG, and backtick-quotes it).  This is the happy path."""
    from src.rewrite.dialects import _requote_identifiers_for_bigquery
    # In PG, "active" after = IS an identifier (column reference).
    parseable = 'SELECT "col" FROM "tbl" WHERE "col" = "other_col"'
    result = _requote_identifiers_for_bigquery(parseable)
    assert '`col`' in result
    assert '`tbl`' in result
    assert '`other_col`' in result


@pytest.mark.parametrize("target,input_dialect", [
    ("snowflake", "postgres"), ("tsql", "postgres"),
    ("redshift", "postgres"), ("postgres", "bigquery"),
])
def test_cross_dialect_parse_failure_refuses_untranslated_sql(target, input_dialect):
    from src.rewrite.dialects import _translate_raw_sql, PassthroughTranspileError

    with pytest.raises(PassthroughTranspileError, match="Cannot safely transpile"):
        _translate_raw_sql("SELECT ( FROM broken", target, input_dialect)


@pytest.mark.parametrize("target,expression,reason", [
    ("tsql", "SUM(amount) OVER (ORDER BY day ROWS UNBOUNDED PRECEDING)", "NULLS LAST"),
    ("spark", "INITCAP(label)", "delimiters"),
    ("tsql", "SPLIT_PART(label, '-', 2)", "SPLIT_PART"),
    ("bigquery", "SPLIT_PART(label, separator, 2)", "literal delimiter"),
    ("bigquery", "SPLIT_PART('first,second', ',', CASE WHEN RANDOM() < 0.5 THEN -1 ELSE 1 END)",
     "evaluated twice"),
    ("bigquery", "SPLIT_PART(CASE WHEN RANDOM() < 0.5 THEN label END, ',', 1)", "evaluated twice"),
])
def test_lossy_dialect_generation_refuses_statement(target, expression, reason):
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.dialects import _transpile_to_dialect

    with pytest.raises(SemanticBindingError, match=rf"(?i){target}.*{reason}"):
        _transpile_to_dialect(f"SELECT {expression} AS value FROM sales", target)


@pytest.mark.parametrize("authored_dialect", ["postgres", "bigquery"])
def test_spark_refuses_numeric_truncation_in_a_statement(authored_dialect):
    """Bug-17938. Refuse PostgreSQL numeric truncation before Spark SQL is emitted."""
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.dialects import _translate_raw_sql

    with pytest.raises(SemanticBindingError, match=r"spark.*PostgreSQL trunc\(\)"):
        _translate_raw_sql("SELECT TRUNC(amount, 2) AS value FROM sales", "spark", authored_dialect)


@pytest.mark.parametrize("target,call", [
    ("bigquery", "cosd(60)"),
    ("snowflake", "gcd(12, 8)"),
    ("tsql", "lcm(12, 8)"),
    ("bigquery", "erf(0)"),
    ("snowflake", "gamma(5)"),
    ("spark", "factorial(21)"),
    ("tsql", "atan2d(1, 1)"),
    ("bigquery", "SIND(30)"),
    ("tsql", "ACOSD(0.5)"),
    ("bigquery", "ERFC(0)"),
    ("snowflake", "ASIND(0.5)"),
    ("redshift", "ATAND(1)"),
    ("spark", "COTD(30)"),
    ("tsql", "TAND(30)"),
    ("snowflake", "RANDOM_NORMAL(0, 1)"),
    ("bigquery", "random(1, 10)"),
    ("snowflake", "random(1, 10)"),
    ("tsql", "random(1, 10)"),
    ("bigquery", "degrees(1)"),
    ("bigquery", "pi()"),
    ("bigquery", "radians(1)"),
    ("bigquery", "width_bucket(1, 0, 5, 5)"),
    ("spark", "width_bucket(1, ARRAY[0, 5])"),
    ("spark", "trunc(1.5)"),
    ("snowflake", "width_bucket(1, ARRAY[0, 5])"),
    ("tsql", "cbrt(8)"),
    ("tsql", "asinh(1)"),
    ("redshift", "sinh(1)"),
])
def test_postgres_math_without_proven_translation_is_refused(target, call):
    """Bug-14718. Unsupported calls fail before reaching the source."""
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.dialects import render_expression_for_dialect

    function = call.split("(", 1)[0]
    expression = sqlglot.parse_one(call, read="postgres")
    with pytest.raises(SemanticBindingError, match=rf"(?i){target}.*{function}"):
        render_expression_for_dialect(expression, target)


@pytest.mark.parametrize("target,call", [
    ("postgres", "SIND(30)"),
    ("bigquery", "ASINH(1)"),
    ("spark", "CBRT(8)"),
    ("tsql", "PI()"),
])
def test_math_with_native_support_still_renders(target, call):
    from src.rewrite.dialects import _transpile_to_dialect

    assert call in _transpile_to_dialect(f"SELECT {call}", target).upper()


def test_same_postgres_dialect_passthrough_remains_a_noop():
    from src.rewrite.dialects import _translate_raw_sql

    sql = 'SELECT "region" FROM sales'
    assert _translate_raw_sql(sql, "postgres", "postgres") == sql


@pytest.mark.parametrize("dialect", ["postgres", "bigquery"])
def test_canonical_source_sql_requires_one_statement(dialect):
    from src.rewrite.dialects import PassthroughTranspileError, _transpile_to_dialect

    with pytest.raises(PassthroughTranspileError, match="exactly one SQL statement"):
        _transpile_to_dialect("SELECT 1; SELECT 2", dialect)


@pytest.mark.asyncio
async def test_bug9928_translation_refusal_is_422_before_any_executor(monkeypatch):
    import src.api.query_observation as qr_query_observation
    import src.api.query_parameters as qr_query_parameters

    import types
    from unittest.mock import AsyncMock, MagicMock
    from fastapi import HTTPException
    from src.api import routes
    from src.ir.logical_query import BoundQuery
    from src.rewrite.dialects import _translate_raw_sql

    body = routes.ExecuteRequest(
        model_id=str(label_id("model-1")), raw_query='SELECT region FROM shop', force_route="source",
    )
    bound = BoundQuery(
        logical_query=routes._parse(body), model=types.SimpleNamespace(id=label_id("model-1")),
        resolved_measures=[], resolved_dimensions=[], resolved_filters=[],
    )
    preparation = types.SimpleNamespace(
        bound=bound, persona=None, field_compatibility=None,
        compiled_rls=None, rls_policy_hash="none",
    )

    async def translate_at_route(*args, **kwargs):
        # A real failed cross-dialect parse at the translation owner; the
        # controller must never dispatch its untranslated statement.
        return _translate_raw_sql("SELECT ( FROM broken", "tsql", "postgres")

    executor = AsyncMock()
    monkeypatch.setattr(qr_query_parameters, "_bind_query_parameters", AsyncMock())
    monkeypatch.setattr('src.api.governed_query._prepare_governed_query', AsyncMock(return_value=preparation))
    monkeypatch.setattr('src.routing.router.route_query', translate_at_route)
    monkeypatch.setattr('src.api.query_failure_log._log_query_failure', AsyncMock())
    monkeypatch.setattr(qr_query_observation, "execute_with_observation", executor)
    table_result = MagicMock()
    table_result.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.execute.return_value = table_result
    with pytest.raises(HTTPException) as error:
        await routes._handle_execute(
            body, db=db, persona_id=None,
            user_identity="analyst@acme", tenant_id="acme",
        )
    assert error.value.status_code == 422
    assert "Cannot safely transpile" in str(error.value.detail)
    assert error.value.detail["error_type"] == "feature_not_supported"
    assert error.value.detail["sqlstate"] == "0A000"
    executor.assert_not_awaited()


@pytest.mark.parametrize("index", ["3", "-1", "n"])
def test_bigquery_split_part_missing_elements_are_safe(index):
    from src.rewrite.dialects import _transpile_to_dialect

    rendered = _transpile_to_dialect(f"SELECT SPLIT_PART(label, ',', {index}) FROM t", "bigquery")
    access = sqlglot.parse_one(rendered, read="bigquery").find(sqlglot.exp.Bracket)
    assert access.args["safe"]
    if index == "3":
        assert access.expressions[0].this == "2"
    else:
        assert access.find(sqlglot.exp.ArraySize)


def test_bigquery_empty_delimiter_treats_whole_string_as_one_field():
    from src.rewrite.dialects import _transpile_to_dialect

    rendered = _transpile_to_dialect("SELECT SPLIT_PART(label, '', n) FROM t", "bigquery")
    translated = sqlglot.parse_one(rendered, read="bigquery").sql("sqlite")
    with sqlite3.connect(":memory:") as db:
        def fail(message):
            raise ValueError(message)

        db.create_function("ERROR", 1, fail)
        db.execute("CREATE TABLE t(label TEXT, n INT)")
        db.executemany("INSERT INTO t VALUES (?, ?)", [
            ("abc", 1), ("abc", -1), ("abc", 2), ("abc", -2), ("", 1), (None, 2), ("abc", None),
        ])
        assert db.execute(translated).fetchall() == [("abc",), ("abc",), ("",), ("",), ("",), (None,), (None,)]
        db.execute("INSERT INTO t VALUES ('abc', 0)")
        with pytest.raises(sqlite3.OperationalError, match="user-defined function"):
            db.execute(translated).fetchall()
