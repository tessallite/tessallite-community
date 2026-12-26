"""
Contract tests for the input-dialect boundary.

The query-router must parse incoming SQL in the dialect the producer wrote
it in, not in a single hardcoded dialect. Identifier quoting differs by
dialect (Postgres ``"x"`` vs BigQuery ``` `x` ```), and silently misparsing
quoted identifiers as string literals produces "non-integer constant in
GROUP BY" errors at the source DB.

These tests pin the contract: for every supported input dialect, a
representative ``SELECT col, SUM(m) FROM model [WHERE …] GROUP BY col``
must parse with the column extracted as a column — not a literal.
"""
import pytest

from src.parsing.sql_parser import _normalize_dialect, parse_sql_to_ir


# ---------------------------------------------------------------------------
# Dialect alias normalisation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "alias, canonical",
    [
        (None, "postgres"),
        ("", "postgres"),
        ("postgres", "postgres"),
        ("postgresql", "postgres"),
        ("PostgreSQL", "postgres"),
        ("PG", "postgres"),
        ("jdbc", "postgres"),     # JDBC = Postgres wire protocol
        ("bigquery", "bigquery"),
        ("BigQuery", "bigquery"),
        ("spark", "spark"),
        ("spark_sql", "spark"),
        ("hadoop_spark", "spark"),
        ("mssql", "tsql"),
        ("sqlserver", "tsql"),
        ("databricks", "databricks"),
    ],
)
def test_dialect_alias_normalises(alias, canonical):
    assert _normalize_dialect(alias) == canonical


@pytest.mark.parametrize("dialect", ["bigquerry", "not_a_dialect"])
def test_unknown_input_dialect_is_refused_by_parser_and_request(dialect):
    """Bug-14103."""
    from pydantic import ValidationError

    from src.api.query_contracts import ExecuteRequest
    from src.parsing.sql_parser import UnknownInputDialect

    sql = "SELECT region FROM model"
    with pytest.raises(UnknownInputDialect, match="Unknown SQL input dialect"):
        parse_sql_to_ir(sql, "model-1", input_dialect=dialect)
    with pytest.raises(ValidationError) as refused:
        ExecuteRequest(model_id="model-1", raw_query=sql, dialect=dialect)
    assert refused.value.errors()[0]["type"] == "unknown_input_dialect"
    assert refused.value.errors()[0]["loc"] == ("dialect",)


# ---------------------------------------------------------------------------
# Quoting contract: column references must come out as columns, not literals
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "input_dialect, sql",
    [
        # Postgres / ANSI / Snowflake style: double-quoted identifiers.
        ("postgres",
         'SELECT "channel_code", SUM(amount) FROM model GROUP BY "channel_code"'),
        ("postgresql",
         'SELECT "channel_code", SUM(amount) FROM model GROUP BY "channel_code"'),
        # BigQuery / MySQL style: backtick identifiers.
        ("bigquery",
         "SELECT `channel_code`, SUM(amount) FROM model GROUP BY `channel_code`"),
        ("hadoop_spark",
         "SELECT `channel_code`, SUM(amount) FROM model GROUP BY `channel_code`"),
        ("sqlserver",
         "SELECT [channel_code], SUM(amount) FROM model GROUP BY [channel_code]"),
    ],
)
def test_quoted_identifier_parses_as_column(input_dialect, sql):
    """Bug-14459. Regression for the original pivot-table bug: a quoted identifier in
    GROUP BY must end up in ``grain`` as the column name, not be silently
    swallowed as a string literal."""
    q = parse_sql_to_ir(sql, "model-1", input_dialect=input_dialect)
    assert q.grain == ["channel_code"], (
        f"GROUP BY identifier dropped under input_dialect={input_dialect!r}; "
        f"grain={q.grain!r}"
    )
    assert "channel_code" in q.requested_dimensions
    assert "amount" in q.requested_measures


def test_default_dialect_is_postgres():
    """No ``input_dialect`` argument should behave the same as Postgres —
    that is the canonical internal dialect, and JDBC clients (which speak
    the Postgres wire protocol) rely on this default."""
    sql = 'SELECT "active_flag", COUNT(*) FROM t GROUP BY "active_flag"'
    q = parse_sql_to_ir(sql, "model-1")
    assert q.grain == ["active_flag"]


@pytest.mark.parametrize("dialect, binary_literal", [
    ("postgres", "DECODE('{hex}', 'hex')"),
    ("tsql", "CONVERT(VARBINARY(MAX), '{hex}', 2)"),
    ("bigquery", "FROM_HEX('{hex}')"),
    ("snowflake", "HEX_DECODE_BINARY('{hex}')"),
    ("redshift", "TO_VARBYTE('{hex}', 'hex')"),
    ("spark", "UNHEX('{hex}')"),
])
def test_binary_member_predicates_keep_native_byte_values(dialect, binary_literal):
    from sqlglot import exp, parse_one

    from src.rewrite.dialects import render_tree_for_dialect

    canonical = parse_one(
        """SELECT "Status" FROM "model"
           WHERE "Status" = DECODE('', 'hex') OR "Status" = DECODE('00ff', 'hex') OR "Status" IS NULL""",
        read="postgres",
    )
    native = parse_one(render_tree_for_dialect(canonical, dialect), read=dialect)
    predicate = native.args["where"]
    assert {term.expression for term in predicate.find_all(exp.EQ) if term.this.name == "Status"} == {
        parse_one(binary_literal.format(hex=payload), read=dialect) for payload in ("", "00ff")
    }
    blank, = predicate.find_all(exp.Is)
    assert blank.this.name == "Status" and isinstance(blank.expression, exp.Null)


def test_postgres_pivot_shape_round_trip():
    """End-to-end shape the MeasureQueryPanel emits."""
    sql = (
        'SELECT "channel_code", "active_flag", "base_amount" '
        'FROM "modely" '
        'GROUP BY "channel_code", "active_flag"'
    )
    q = parse_sql_to_ir(sql, "model-1", input_dialect="postgresql")
    assert set(q.grain) == {"channel_code", "active_flag"}
    # base_amount appears in the SELECT list with no aggregate function — the
    # binder will resolve it as a measure using its default_agg, but the
    # parser sees a bare reference, which is the producer's contract here.
    assert "base_amount" in (q.requested_measures + q.requested_dimensions)


def test_input_dialect_recorded_on_logical_query():
    """The rewriter's raw-AST re-parses must use the same dialect the
    parser used; the IR carries the value to keep them consistent."""
    q = parse_sql_to_ir(
        'SELECT "x" FROM t', "m1", input_dialect="postgresql",
    )
    assert q.input_dialect == "postgres"

    q2 = parse_sql_to_ir(
        "SELECT `x` FROM t", "m1", input_dialect="bigquery",
    )
    assert q2.input_dialect == "bigquery"


def test_declared_dialect_preflight_preserves_literal_filter_value():
    query = parse_sql_to_ir(
        r"SELECT region FROM t WHERE region = 'line\nbreak'", "m1", input_dialect="bigquery",
    )
    assert query.filters[0].value == "line\nbreak"


@pytest.mark.parametrize("canonical, expected", [
    ('SELECT source_system, total_amount FROM '
     '(SELECT \'SRC\' AS "source_system", 3 AS "total_amount") AS s '
     'WHERE total_amount > 0 ORDER BY total_amount DESC, source_system', [("SRC", 3)]),
    ('WITH dupes AS (SELECT 7 AS "amount") SELECT amount FROM "dupes"', [(7,)]),
    ('SELECT s."Name", s."name", s.VALUE FROM '
     '(SELECT 1 AS "Name", 2 AS "name", 3 AS value) AS s', [(1, 2, 3)]),
])
def test_canonical_identifier_identity_survives_source_render(canonical, expected):
    """Logical aliases keep their PostgreSQL identity on a case-folding source."""
    import sqlglot
    from sqlglot.executor import execute
    from src.rewrite.dialects import render_tree_for_dialect

    rendered = render_tree_for_dialect(sqlglot.parse_one(canonical, read="postgres"), "snowflake")
    assert execute(rendered, dialect="snowflake").rows == expected


def test_literal_array_predicates_keep_null_and_empty_truth_values():
    import sqlglot
    from sqlglot.executor import execute
    from src.rewrite.dialects import render_tree_for_dialect

    query = "SELECT 1 = ANY(ARRAY[NULL,1]), 2 = ANY(ARRAY[NULL,1]), " \
            "2 >= ALL(ARRAY[0,1]), 0 >= ALL(ARRAY[NULL,1]), " \
            "NULL = ANY(ARRAY[]::int[]), NULL = ALL(ARRAY[]::int[]), " \
            "9007199254740993::bigint = ANY(ARRAY[9007199254740992::bigint,NULL::double precision])"
    rendered = render_tree_for_dialect(sqlglot.parse_one(query, read="postgres"), "snowflake")
    assert execute(rendered, dialect="snowflake").rows == [(True, None, True, False, False, True, True)]


@pytest.mark.parametrize("query,reason", [
    ("SELECT 16777216::bigint = ANY(ARRAY[16777217::real])", "single-precision"),
    ("SELECT 16777217::float4", "single-precision"),
    ("SELECT 16777217::float(24)", "FLOAT precision"),
    ("SELECT 1 < ANY(ARRAY[1,'2.3'])", "mixed scalar or element"),
    ("SELECT 1 < ANY(ARRAY['2.3'::int,1])", "text-to-numeric"),
    ("SELECT '2.3'::int < ANY(ARRAY[1,2])", "text-to-numeric"),
    ("SELECT 1 = ANY(ARRAY[NULL])", "mixed scalar or element"),
    ("SELECT EXTRACT(EPOCH FROM AGE(TIMESTAMP '2026-01-01' + RANDOM() * INTERVAL '1 second', TIMESTAMP '2026-01-01'))", "AGE with volatile"),
    ("SELECT AGE(CAST(custom_clock() AS TIMESTAMP), TIMESTAMP '2026-01-01')", "AGE with volatile"),
    ("SELECT c.k,x.r FROM customers c CROSS JOIN LATERAL (SELECT RANDOM() AS r FROM facts f WHERE f.k=c.k ORDER BY f.v LIMIT 1) x", "requires stable expressions"),
    ("SELECT c.k,x.v FROM customers c LEFT JOIN LATERAL (SELECT f.v FROM facts f WHERE f.k=c.k AND RANDOM()>0.5 ORDER BY f.v LIMIT 1) x ON TRUE", "requires stable expressions"),
    ("SELECT c.k,x.v FROM customers c CROSS JOIN LATERAL (SELECT f.v FROM facts f WHERE f.k=c.k ORDER BY custom_rank(f.v) LIMIT 1) x", "requires stable expressions"),
])
def test_snowflake_refuses_unproven_precision_coercion_and_repeated_evaluation(query, reason):
    """Bugs13012/13013/13015/13016: fail before source I/O, not with wrong values."""
    import sqlglot
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.dialects import render_tree_for_dialect

    with pytest.raises(SemanticBindingError, match=reason):
        render_tree_for_dialect(sqlglot.parse_one(query, read="postgres"), "snowflake")


def test_quantified_arrays_keep_supported_common_types_and_double_precision():
    """Bugs13012/13013: the proof guard preserves declared numeric/text cases."""
    import sqlite3
    import sqlglot
    from src.rewrite.dialects import render_tree_for_dialect

    query = "SELECT 'SUCCESS' = ANY(ARRAY['SUCCESS','FAILED','PENDING']), " \
            "3 >= ALL(ARRAY[0::numeric,1,2]), NULL = ANY(ARRAY[NULL]), " \
            "'a' = ANY(ARRAY[NULL]), " \
            "9007199254740993::bigint = ANY(ARRAY[9007199254740992::bigint,NULL::double precision]), " \
            "16777217::float, 16777217::float(25)"
    rendered = render_tree_for_dialect(sqlglot.parse_one(query, read="postgres"), "snowflake")
    with sqlite3.connect(":memory:") as connection:
        executable = sqlglot.transpile(rendered, read="snowflake", write="sqlite")[0]
        assert connection.execute(executable).fetchall() == [(True, True, None, None, True, 16777217, 16777217)]


def test_quantified_arrays_over_typed_columns_on_snowflake():
    """Bugs 17069/17070/17072: both empty literal-array forms fold over a typed
    column, NULL rows included, inside a window ORDER BY too; a cast nonempty
    array keeps its element conversions."""
    import sqlite3
    import sqlglot
    from sqlglot.schema import MappingSchema
    from src.rewrite.dialects import render_tree_for_dialect

    query = ("SELECT e.i = ANY('{}'::int[]), e.i = SOME(ARRAY[]::int[]), e.i = ALL('{}'::int[]), "
             "RANK() OVER (ORDER BY e.i = ANY('{}'::int[])), 7 = ANY(ARRAY[5,6.5]::int[]), "
             "e.i = ANY(ARRAY[1,NULL]::bigint[]) FROM e")
    schema = MappingSchema({"e": {"i": "int"}}, dialect="postgres")
    rendered = render_tree_for_dialect(sqlglot.parse_one(query, read="postgres"), "snowflake", schema=schema)
    window = sqlglot.parse_one(rendered, read="snowflake").find(sqlglot.exp.Window)
    assert window.find(sqlglot.exp.Column) is not None
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE e(i INTEGER)")
        connection.executemany("INSERT INTO e VALUES(?)", [(1,), (None,)])
        executable = sqlglot.transpile(rendered, read="snowflake", write="sqlite")[0]
        rows = connection.execute(executable).fetchall()
        assert sorted(rows, key=repr) == [(0, 0, 1, 1, 1, 1), (0, 0, 1, 1, 1, None)]


def test_canonical_random_is_fractional_at_native_draw_boundaries():
    """Bug-13014: the full signed RNG range maps to fractions strictly below 1."""
    import math
    from decimal import Decimal
    import sqlglot
    from sqlglot import exp
    from sqlglot.executor.python import PythonExecutor
    from sqlglot.executor.table import ensure_tables
    from sqlglot.optimizer import optimize
    from sqlglot.planner import Plan
    from src.rewrite.dialects import render_tree_for_dialect

    rendered = render_tree_for_dialect(sqlglot.parse_one("SELECT RANDOM()", read="postgres"), "snowflake")
    native = sqlglot.parse_one(rendered, read="snowflake")
    draws = list(native.find_all(exp.Rand))
    assert len(draws) == 1
    draws[0].replace(exp.column("raw_rng"))
    # Supply native signed draws; keep its NUMBER arithmetic exact until the
    # explicit DOUBLE conversion. The local interpreter lacks FLOOR itself.
    native = native.from_("rng")
    tables = ensure_tables({"rng": [{"raw_rng": Decimal(r)} for r in (-2**63, -1, 0, 2**63-1)]}, dialect="snowflake")
    plan = Plan(optimize(native, {"rng": {"raw_rng": "DECIMAL(20,0)"}}, dialect="snowflake", leave_tables_isolated=True))
    result = PythonExecutor(env={"FLOOR": math.floor}, tables=tables).execute(plan)
    values = [float(row[0]) for row in result.rows]
    assert result.columns == ("random",)
    assert values == [0.0, 0.5 - 2**-53, 0.5, 1.0 - 2**-53]
    assert all(0 <= value < 1 for value in values)


@pytest.mark.parametrize("dialect", ["snowflake", "bigquery", "tsql", "redshift"])
def test_filtered_counts_preserve_row_count_distinct_and_empty_inputs(dialect):
    import sqlite3
    import sqlglot
    from src.rewrite.dialects import render_tree_for_dialect

    query = "SELECT COUNT(*) FILTER (WHERE v>0), COUNT(DISTINCT v) FILTER (WHERE v>0), " \
            "COUNT(DISTINCT v ORDER BY v ASC NULLS FIRST) FILTER (WHERE v IS NULL OR v>0), " \
            "SUM(v) FILTER (WHERE v>0), COUNT(*) FILTER (WHERE v>10), SUM(v) FILTER (WHERE v>10) " \
            "FROM (SELECT 1 AS v UNION ALL SELECT 1 UNION ALL SELECT 0 UNION ALL SELECT NULL) AS t"
    rendered = render_tree_for_dialect(sqlglot.parse_one(query, read="postgres"), dialect)
    assert not sqlglot.parse_one(rendered, read=dialect).find(sqlglot.exp.Filter)
    with sqlite3.connect(":memory:") as connection:
        executable = sqlglot.transpile(rendered, read=dialect, write="sqlite")[0]
        assert connection.execute(executable).fetchall() == [(2, 1, 1, 2, 0, None)]


@pytest.mark.parametrize("value, pattern, escape, expected", [
    ("PAY123", "(PAY|TXN|REF)%", "\\", True),
    ("prePAY123", "(PAY|TXN|REF)%", "\\", False),
    ("a.b", "a.b", "\\", True),
    ("axb", "a.b", "\\", False),
    ("A\nZ", "A_Z", "\\", True),
    ("a_xyz", "a!_%", "!", True),
    ("abxyz", "a!_%", "!", False),
])
def test_similar_to_preserves_sql_pattern_semantics(value, pattern, escape, expected):
    import re
    import sqlglot
    from sqlglot import exp
    from src.rewrite.dialects import render_tree_for_dialect

    expression = exp.Escape(
        this=exp.SimilarTo(this=exp.Literal.string(value), expression=exp.Literal.string(pattern)),
        expression=exp.Literal.string(escape),
    )
    rendered = render_tree_for_dialect(expression, "snowflake")
    regex = sqlglot.parse_one(rendered, read="snowflake")
    flags = re.DOTALL if "s" in regex.args["flag"].this else 0
    assert bool(re.fullmatch(regex.expression.this, value, flags=flags)) is expected


@pytest.mark.parametrize("dialect, operator", [
    ("bigquery", "REGEXP_CONTAINS"),
    ("spark", "RLIKE"),
])
@pytest.mark.parametrize("value, pattern, escape, expected", [
    ("Cafe", "Caf%", None, True),
    ("preCafe", "Caf%", None, False),
    ("Cafe\nend", "Caf%", None, True),
    ("Caf\n", "Caf", None, False),
    ("a.b", "a.b", None, True),
    ("axb", "a.b", None, False),
    ("a%b", "a!%b", "!", True),
    ("axxb", "a!%b", "!", False),
    ("PAY123", "(PAY|TXN)%", None, True),
    ("prePAY123", "(PAY|TXN)%", None, False),
    ("B7", "[A-C][0-9]", None, True),
    ("z", "[a-zA-Z0-9]", None, True),
    ("F", "[a-zA-Z0-9]", None, True),
    ("8", "[a-zA-Z0-9]", None, True),
    ("?", "[a-zA-Z0-9]", None, False),
    ("Q", "[^0-9]", None, True),
    ("5", "[^0-9]", None, False),
    (" ", "[a _.,/]", None, True),
    ("_", "[a _.,/]", None, True),
    (".", "[a _.,/]", None, True),
    (",", "[a _.,/]", None, True),
    ("/", "[a _.,/]", None, True),
    ("_", "[a!_b]", "!", True),
    ("x", "[a!_b]", "!", False),
    ("_tail", "[a!_b]%", "!", True),
    ("x_tail", "[a!_b]%", "!", False),
    ("_", "[__]", "_", True),
    ("x", "[__]", "_", False),
    (" ", "[! ]", "!", True),
    (".", "[!.]", "!", True),
    (",", "[!,]", "!", True),
    ("/", "[!/]", "!", True),
    (".", "[..]", ".", True),
    ("x", "[..]", ".", False),
    ("?", "(??)", "?", True),
    ("a_b", "a!_b", "!", True),
    ("a-b", "a!-b", "!", True),
])
def test_similar_to_lowers_to_whole_string_regex(dialect, operator, value, pattern, escape, expected):
    import re
    import sqlglot
    from sqlglot import exp
    from src.rewrite.dialects import render_tree_for_dialect

    predicate = exp.SimilarTo(this=exp.Literal.string(value), expression=exp.Literal.string(pattern))
    if escape is not None:
        predicate = exp.Escape(this=predicate, expression=exp.Literal.string(escape))
    rendered = render_tree_for_dialect(predicate, dialect)
    assert operator in rendered and "SIMILAR TO" not in rendered
    parsed = sqlglot.parse_one(rendered, read=dialect)
    assert isinstance(parsed, exp.RegexpLike)
    regex = parsed.expression.this
    assert regex.startswith(r"(?s)\A(") and regex.endswith(r")\z")
    assert bool(re.search(regex.replace(r"\z", r"\Z"), value)) is expected


@pytest.mark.parametrize("dialect", ["bigquery", "spark"])
def test_similar_to_refuses_patterns_without_an_exact_portable_translation(dialect):
    from sqlglot import exp
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.dialects import render_tree_for_dialect

    for pattern in (exp.column("dynamic_pattern"), exp.Literal.string("abc\\"),
                    exp.Literal.string("[[:digit:]]"), exp.Literal.string("[a&&b]"),
                    exp.Literal.string("[a[b]]"), exp.Literal.string("[a&b]"),
                    exp.Literal.string("[a:b]"), exp.Literal.string("[-a]"),
                    exp.Literal.string("[a-]"), exp.Literal.string("[z-a]"),
                    exp.Literal.string("[a-b-c]"), exp.Literal.string("[a^b]"),
                    exp.Literal.string("[]a]"), exp.Literal.string("(?i)a")):
        predicate = exp.SimilarTo(this=exp.column("name"), expression=pattern)
        with pytest.raises(SemanticBindingError, match="SIMILAR TO"):
            render_tree_for_dialect(predicate, dialect)
    for pattern, escape in (("[a&!&b]", "!"), (r"[\d]", ""),
                            (r"[\d]", "!"), ("[a_b]", "_"),
                            ("[^a]", "^"), ("[a-z]", "-"), ("[a]", "]")):
        predicate = exp.Escape(
            this=exp.SimilarTo(this=exp.column("name"), expression=exp.Literal.string(pattern)),
            expression=exp.Literal.string(escape),
        )
        with pytest.raises(SemanticBindingError, match="SIMILAR TO"):
            render_tree_for_dialect(predicate, dialect)
    for pattern, escape in (("[a!bb]", "!"), ("[a!&b]", "!"),
                            ("[a!-b]", "!"), ("[a!]", "!"),
                            ("[a!-z]", "!"), ("[!!]", "!")):
        predicate = exp.Escape(
            this=exp.SimilarTo(this=exp.column("name"), expression=exp.Literal.string(pattern)),
            expression=exp.Literal.string(escape),
        )
        with pytest.raises(SemanticBindingError, match="SIMILAR TO character class on this source"):
            render_tree_for_dialect(predicate, dialect)


def test_similar_to_dialect_outcomes_and_bigquery_source_transpile():
    import sqlglot
    from sqlglot import exp
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.dialects import (
        _requote_identifiers_for_bigquery, _transpile_to_dialect, render_tree_for_dialect,
    )

    query = "SELECT x FROM t WHERE x SIMILAR TO 'Caf%'"
    for dialect in ("postgres", "redshift"):
        rendered = render_tree_for_dialect(sqlglot.parse_one(query, read="postgres"), dialect)
        assert isinstance(sqlglot.parse_one(rendered, read=dialect).find(exp.SimilarTo), exp.SimilarTo)
    snowflake = render_tree_for_dialect(sqlglot.parse_one(query, read="postgres"), "snowflake")
    assert isinstance(sqlglot.parse_one(snowflake, read="snowflake").find(exp.RegexpLike), exp.RegexpLike)
    from src.rewrite.dialects import _dialect_from_connection_type
    assert _dialect_from_connection_type("databricks") == "spark"
    assert _dialect_from_connection_type("hadoop_spark") == "spark"
    for render in (_transpile_to_dialect, _requote_identifiers_for_bigquery):
        bigquery = render(query, "bigquery") if render is _transpile_to_dialect else render(query)
        assert isinstance(sqlglot.parse_one(bigquery, read="bigquery").find(exp.RegexpLike), exp.RegexpLike)
        with pytest.raises(SemanticBindingError, match="SIMILAR TO"):
            invalid = "SELECT x FROM t WHERE x SIMILAR TO dynamic_pattern"
            render(invalid, "bigquery") if render is _transpile_to_dialect else render(invalid)
    with pytest.raises(SemanticBindingError, match="SIMILAR TO on SQL Server"):
        render_tree_for_dialect(sqlglot.parse_one(query, read="postgres"), "tsql")
    with pytest.raises(SemanticBindingError, match="SIMILAR TO on SQL Server"):
        _transpile_to_dialect(query, "tsql")


@pytest.mark.parametrize("join", ["LEFT", "CROSS"])
def test_lateral_topn_preserves_duplicates_unmatched_rows_and_star_projection(join):
    import sqlite3
    import sqlglot
    from sqlglot.optimizer.qualify import qualify
    from src.rewrite.dialects import render_tree_for_dialect

    query = (
        "WITH customers AS (SELECT 1 AS k UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT NULL), "
        "facts AS (SELECT 1 AS k,10 AS v UNION ALL SELECT 1,20 UNION ALL SELECT 1,20 "
        "UNION ALL SELECT 1,30 UNION ALL SELECT 2,40 UNION ALL SELECT NULL,50) "
        f"SELECT c.k,x.* FROM customers c {join} JOIN LATERAL "
        "(SELECT f.v FROM facts f WHERE f.k=c.k ORDER BY f.v DESC LIMIT 2 OFFSET 1) x ON TRUE "
        "ORDER BY c.k NULLS LAST,x.v DESC"
    )
    rendered = render_tree_for_dialect(sqlglot.parse_one(query, read="postgres"), "snowflake")
    tree = qualify(sqlglot.parse_one(rendered, read="snowflake"), dialect="snowflake", infer_schema=False)
    with sqlite3.connect(":memory:") as connection:
        result = connection.execute(tree.sql(dialect="sqlite"))
        assert len(result.description) == 2
        assert result.fetchall() == ([(1, 20), (1, 20), (2, None), (3, None), (None, None)]
                                     if join == "LEFT" else [(1, 20), (1, 20)])


def test_quantified_fragment_retains_declared_column_types():
    import sqlite3
    import sqlglot
    from sqlglot import exp
    from src.rewrite.dialects import render_tree_for_dialect

    fragment = sqlglot.parse_one("a >= ALL(ARRAY[b,c])", read="postgres")
    for column in fragment.find_all(exp.Column):
        column.type = exp.DataType.build("DECIMAL(12,2)")
    rendered = render_tree_for_dialect(fragment, "snowflake")
    with sqlite3.connect(":memory:") as connection:
        assert connection.execute(
            f"SELECT {rendered} FROM (SELECT 4 AS a,1 AS b,3 AS c UNION ALL SELECT 2,1,NULL)"
        ).fetchall() == [(1,), (None,)]


def test_physical_type_schema_retains_columns_from_both_dimension_aliases():
    import sqlite3
    import sqlglot
    from types import SimpleNamespace
    from src.rewrite.dialects import render_tree_for_dialect
    from src.rewrite.table_resolution import source_type_schema

    tables = {role: SimpleNamespace(physical_name="data.t") for role in ("billing", "shipping")}
    columns = {name: {"column_name": name, "model_table_id": role, "data_type": "numeric"}
               for name, role in [("amount", "billing"), ("fee", "billing"), ("tax", "shipping")]}
    schema = source_type_schema(tables, columns)
    query = sqlglot.parse_one("SELECT amount >= ALL(ARRAY[fee,tax]) FROM data.t", read="postgres")
    rendered = render_tree_for_dialect(query, "snowflake", schema=schema)
    with sqlite3.connect(":memory:") as connection:
        connection.execute("ATTACH DATABASE ':memory:' AS data")
        connection.execute("CREATE TABLE data.t(amount NUMERIC,fee NUMERIC,tax NUMERIC)")
        connection.executemany("INSERT INTO data.t VALUES(?,?,?)", [(10, 1, 2), (1, None, 0)])
        assert connection.execute(rendered).fetchall() == [(1,), (None,)]


@pytest.mark.parametrize("dialect", ["postgres", "snowflake", "bigquery", "spark", "tsql", "redshift"])
@pytest.mark.parametrize("text", ["line\nbreak", "NULL AS x FROM forbidden --"])
def test_postgres_escaped_text_remains_a_literal(dialect, text):
    import sqlglot
    from sqlglot import exp
    from src.rewrite.dialects import render_tree_for_dialect

    authored = "SELECT E'" + text + "' AS message"
    query = parse_sql_to_ir(authored + " FROM modely LIMIT 1", "model-1")
    intermediate = sqlglot.parse_one(query.select_expressions[0].raw_text, read="postgres")
    assert intermediate.unalias().to_py() == text
    rendered = render_tree_for_dialect(sqlglot.parse_one(authored, read="postgres"), dialect)
    parsed = sqlglot.parse_one(rendered, read=dialect)
    assert parsed.selects[0].unalias().to_py() == text, {
        "authored": authored, "rendered": rendered,
        "rendered_codes": list(map(ord, rendered)),
        "actual_codes": list(map(ord, parsed.selects[0].unalias().to_py())),
        "expected_codes": list(map(ord, text)),
    }
    assert not list(parsed.find_all(exp.Table))


@pytest.mark.parametrize("literal", ["b'abc'", "b'NULL AS x FROM forbidden --'", r"b'\xff'"])
def test_authored_byte_literals_are_refused_before_canonical_storage(literal):
    """Bug-13382: a BigQuery byte literal cannot become stored PostgreSQL text."""
    from src.ir.logical_query import SemanticBindingError

    with pytest.raises(SemanticBindingError, match="Byte literals are not supported"):
        parse_sql_to_ir(
            f"SELECT {literal} AS payload FROM modely LIMIT 1",
            "model-1", input_dialect="bigquery",
        )


@pytest.mark.parametrize("input_dialect", [
    "postgres", "bigquery", "snowflake", "spark", "tsql", "redshift",
])
def test_byte_literal_parse_failures_keep_guidance(input_dialect):
    """Bug-13382: parser failures must retain the authored-byte refusal."""
    from src.ir.logical_query import SemanticBindingError

    with pytest.raises(SemanticBindingError, match="Byte literals are not supported"):
        parse_sql_to_ir(
            "SELECT b'abc' AS payload FROM modely LIMIT 1",
            "model-1", input_dialect=input_dialect,
        )


@pytest.mark.parametrize("literal", ["rb'abc'", "br'abc'", "RB'abc'", "Br'abc'"])
def test_bigquery_raw_byte_literals_keep_guidance(literal):
    """Bug-13382: BigQuery's raw byte prefixes cannot become generic syntax errors."""
    from src.ir.logical_query import SemanticBindingError

    with pytest.raises(SemanticBindingError, match="Byte literals are not supported"):
        parse_sql_to_ir(
            f"SELECT {literal} AS payload FROM modely LIMIT 1",
            "model-1", input_dialect="bigquery",
        )


@pytest.mark.parametrize("literal", ["b'0101'", "B'0101'", "x'ff'"])
def test_postgres_bit_and_hex_literals_stay_accepted(literal):
    """Bug-13382: PostgreSQL bit and hex tokens are not byte strings."""
    query = parse_sql_to_ir(
        f"SELECT {literal} AS payload FROM modely LIMIT 1",
        "model-1", input_dialect="postgres",
    )
    assert query.select_expressions


@pytest.mark.asyncio
@pytest.mark.parametrize("route_name", ["execute", "explain"])
async def test_byte_literal_refusal_is_a_semantic_client_error(route_name):
    """Bug-13382: both query routes return the byte guidance as a client verdict."""
    from unittest.mock import AsyncMock, patch
    from fastapi import HTTPException
    from src.api import routes

    body = routes.ExecuteRequest(
        model_id="model-1", raw_query="SELECT b'abc' AS payload FROM modely LIMIT 1",
        dialect="bigquery",
    )
    with patch("src.api.query_parameters._bind_query_parameters", new_callable=AsyncMock):
        with pytest.raises(HTTPException) as caught:
            if route_name == "execute":
                await routes._handle_execute(body, object(), user_identity="user@example.com")
            else:
                await routes._handle_explain(body, object())
    assert caught.value.status_code == 422
    assert "Byte literals are not supported" in caught.value.detail


def test_stored_uda_byte_literal_is_refused_before_source_render():
    """Bug-13382: existing stored expressions cannot reach source SQL."""
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.uda import _render_uda_expression

    with pytest.raises(SemanticBindingError, match="Byte literals are not supported"):
        _render_uda_expression(
            expression="b'abc'", table_alias="t", target_dialect="bigquery",
        )


def test_stored_calculated_measure_byte_literal_is_refused_at_query_time():
    """Bug-13382: the shared calculated-measure parser guards restored models."""
    from shared.semantic.calculated_expression import ExpressionValidationError, parse_expression

    with pytest.raises(ExpressionValidationError, match="Byte literals are not supported"):
        parse_expression('measure("sales") + b\'abc\'')


def test_stored_calculated_dimension_byte_literal_is_refused_on_source_and_raw_routes():
    """Bug-13382: neither calculated-dimension route can emit the literal."""
    import types

    from src.ir.logical_query import SemanticBindingError
    from src.rewrite.source_select_pieces import _bind_calc_dimension

    dimension = types.SimpleNamespace(calc_expression="b'abc'", calc_expression_tables=[])
    with pytest.raises(SemanticBindingError, match="Byte literals are not supported"):
        _bind_calc_dimension(
            dimension, {}, {}, model_tables_by_id={}, tables_by_id={}, selected_table_occurrences={},
        )


@pytest.mark.parametrize("input_dialect, target_dialect, literal, payload", [
    ("spark", "spark", "CAST('abc' AS BINARY)", "abc"),
    ("tsql", "tsql", "CAST('abc' AS VARBINARY)", "abc"),
    ("snowflake", "snowflake", "CAST('abc' AS VARBINARY)", "abc"),
    ("postgres", "snowflake", "CAST(E'abc' AS BYTEA)", "abc"),
    ("postgres", "postgres", "CAST(E'abc' AS BYTEA)", "abc"),
])
def test_explicit_string_to_bytes_cast_keeps_working(input_dialect, target_dialect, literal, payload):
    """Bug-13382: ordinary text-to-binary casts remain accepted."""
    import sqlglot
    from sqlglot import exp
    from src.rewrite.dialects import render_tree_for_dialect

    query = parse_sql_to_ir(
        f"SELECT {literal} AS payload FROM modely LIMIT 1",
        "model-1", input_dialect=input_dialect,
    )
    tree = sqlglot.parse_one(query.select_expressions[0].raw_text, read="postgres")
    assert tree.find(exp.ByteString) is None
    rendered = render_tree_for_dialect(tree, target_dialect)
    result = sqlglot.parse_one(rendered, read=target_dialect).unalias()
    assert isinstance(result, exp.Cast)
    assert isinstance(result.this, exp.Literal) and result.this.is_string
    assert result.this.this == payload


@pytest.mark.parametrize("dialect", ["postgres", "bigquery"])
def test_unterminated_string_is_a_client_syntax_error(dialect):
    """Bug-13382 review: a tokenizer failure is the client's syntax error, not a server fault."""
    from src.parsing.sql_parser import SyntaxErrorInSQL

    with pytest.raises(SyntaxErrorInSQL, match="Malformed SQL"):
        parse_sql_to_ir("SELECT 'unterminated FROM modely", "model-1", input_dialect=dialect)


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["bigquery", "spark", "mysql"])
async def test_parameters_and_named_lists_bind_as_literals_of_the_request_dialect(monkeypatch, dialect):
    """Bug-14078, Bug-13633, Bug-14097, Bug-17680: a bound value reads back unchanged in the
    statement's own dialect. Backslashes, quotes and every digit survive, and an
    ``@name`` inside the author's backslash-escaped string is not a placeholder."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import sqlglot
    from sqlglot import exp

    from src.api import named_list_binding, query_parameters, routes
    from src.params.named_list_resolver import _ResolvedList
    from src.semantic.snapshot_resolver import SnapshotAuthority

    path, amount, member = "C:\\temp\\new'x\\", "1234567890123456789012345678.12345", "a\\b'c"
    shape = SimpleNamespace(
        model_parameter_names={"@Path", "@Amount"},
        model_parameters=[
            {"name": "@Path", "param_type": "string", "default_value": None},
            {"name": "@Amount", "param_type": "number", "default_value": None},
        ],
    )
    channels = _ResolvedList(name="Channels", data_type="string", members=[member], list_type="sql_fixed")
    monkeypatch.setattr(query_parameters, "_resolve_parameter_authority", AsyncMock(
        return_value=(SnapshotAuthority.DEPLOYED, shape),
    ))
    monkeypatch.setattr("src.params.named_list_resolver.load_named_lists", AsyncMock(
        return_value={"@channels": channels},
    ))
    monkeypatch.setattr(named_list_binding, "bind_sql_lists", AsyncMock(return_value={"Channels"}))
    body = routes.ExecuteRequest(
        model_id="model-1", dialect=dialect,
        raw_query=(
            "SELECT region FROM sales WHERE path = @Path AND amount = @Amount "
            "AND channel IN (@Channels) AND note <> 'it\\'s @Path'"
        ),
        session_vars={"app.path": path, "app.amount": amount},
    )

    await routes._bind_query_parameters(body, AsyncMock(), None)

    tree = sqlglot.parse_one(body.raw_query, read=dialect)
    bound = {node.this.name: node.expression for node in tree.find_all(exp.EQ, exp.NEQ)}
    assert bound["path"].to_py() == path
    assert bound["amount"].this == amount
    assert bound["note"].to_py() == "it's @Path"
    assert [value.to_py() for value in tree.find(exp.In).expressions] == [member]


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["bigquery", "spark"])
async def test_named_query_reference_shares_the_placeholder_namespace_in_the_request_dialect(
    monkeypatch, dialect,
):
    """Bug-14078, Bug-17681: a Named Query reference in the dialect's own quoted spelling is
    recognised by the same dialect as the parameters around it, so it is neither
    bound as a parameter nor refused as an unknown placeholder."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from src.api import query_parameters, routes
    from src.semantic.snapshot_resolver import SnapshotAuthority

    shape = SimpleNamespace(
        model_parameter_names={"@Region"},
        model_parameters=[{"name": "@Region", "param_type": "string", "default_value": None}],
    )
    monkeypatch.setattr(query_parameters, "_resolve_parameter_authority", AsyncMock(
        return_value=(SnapshotAuthority.DEPLOYED, shape),
    ))
    monkeypatch.setattr("src.params.named_list_resolver.load_named_lists", AsyncMock(return_value={}))
    load_definitions = AsyncMock(return_value={"@quarterlysales": MagicMock()})
    monkeypatch.setattr("src.routing.named_query_resolver.load_named_queries", load_definitions)
    body = routes.ExecuteRequest(
        model_id="model-1", dialect=dialect,
        raw_query="SELECT * FROM @`QuarterlySales` WHERE region = @Region",
        session_vars={"app.region": "EMEA"},
    )

    await routes._bind_query_parameters(body, AsyncMock(), None)

    assert body.raw_query == "SELECT * FROM @`QuarterlySales` WHERE region = 'EMEA'"
    load_definitions.assert_awaited_once()
