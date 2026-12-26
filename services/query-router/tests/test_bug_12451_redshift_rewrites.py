"""PostgreSQL forms Redshift refuses are rewritten at the render
boundary, or refused with a clear message when Redshift cannot keep their
meaning. Results of each rewrite were compared with PostgreSQL on real data
(work/evidence/group32-redshift-rewrite-equivalence-2026-10-27.json); these
tests keep the forms that produced equal answers."""
from __future__ import annotations

import pytest
import sqlglot
from sqlglot.schema import MappingSchema

from src.ir.logical_query import SemanticBindingError
from src.rewrite.dialects import render_tree_for_dialect


def _redshift(sql: str, schema=None) -> str:
    return render_tree_for_dialect(sqlglot.parse_one(sql, read="postgres"), "redshift", schema=schema)


def test_guarded_integer_division_has_redshift_fractional_scale():
    from shared.semantic.calculated_expression import guard_query_divisions
    from shared.redshift_numeric import numeric_type

    guarded = guard_query_divisions(sqlglot.parse_one("SELECT CAST(units AS INTEGER) / 2 FROM orders", read="postgres"))
    sql = render_tree_for_dialect(guarded, "redshift")
    assert "CAST(units AS INTEGER) * 1.0 / NULLIF(2, 0)" in sql
    division = sqlglot.parse_one(sql, read="redshift").find(sqlglot.exp.Div)
    literal = division.this.expression
    assert numeric_type(literal).sql(dialect="postgres") == "DECIMAL(2, 1)"
    assert numeric_type(division).is_type("decimal")
    assert "CAST(units AS INT) * 1. / NULLIF(2, 0)" in render_tree_for_dialect(guarded, "postgres")


def test_guarded_wide_decimal_keeps_zero_scale_unit():
    from shared.semantic.calculated_expression import guard_query_divisions

    value = "1" + "0" * 35
    guarded = guard_query_divisions(sqlglot.parse_one(
        f"SELECT CAST({value} AS DECIMAL(36,0)) / 100", read="postgres",
    ))
    sql = render_tree_for_dialect(guarded, "redshift")
    assert "AS DECIMAL(36, 0)) * 1. / NULLIF(100, 0)" in sql
    assert " * 1.0" not in sql


def test_guarded_unknown_numerator_is_refused_before_execution():
    from shared.semantic.calculated_expression import guard_query_divisions

    guarded = guard_query_divisions(sqlglot.parse_one("SELECT units / 2 FROM orders", read="postgres"))
    with pytest.raises(SemanticBindingError, match="unknown numerator type"):
        render_tree_for_dialect(guarded, "redshift")


@pytest.mark.parametrize("function", [
    "STDDEV", "STDDEV_SAMP", "STDDEV_POP", "VARIANCE", "VAR_SAMP", "VAR_POP",
])
def test_statistical_aggregate_division_has_a_known_float_numerator(function):
    from shared.semantic.calculated_expression import guard_query_divisions

    guarded = guard_query_divisions(sqlglot.parse_one(
        f"SELECT {function}(score) / COUNT(*) FROM orders", read="postgres",
    ))
    rendered = render_tree_for_dialect(guarded, "redshift")
    assert " * 1. / NULLIF(COUNT(*), 0)" in rendered


@pytest.mark.parametrize("interval,shifted", [
    ("3.189717 second", "loaded_at + INTERVAL '3.189717 SECOND'"),
    # A calendar step keeps the time of day: no DATE cast around the timestamp.
    ("1 month", "DATEADD(MONTH, 1, loaded_at)"),
])
def test_extract_time_part_of_shifted_timestamp_avoids_time_cast_on_redshift(interval, shifted):
    sql = _redshift(
        f"SELECT AVG(EXTRACT(SECOND FROM CAST(loaded_at + INTERVAL '{interval}' AS TIME))) FROM orders"
    )
    assert "AS TIME)" not in sql
    assert "AS DATE)" not in sql
    assert f"EXTRACT(SECOND FROM {shifted})" in sql


@pytest.mark.parametrize("source_key,rollup_key,scale", [
    ("avg_int_third", "rollup_int_third", 19),
    ("avg_bigint_third", "rollup_bigint_third", 10),
    ("avg_decimal_third", "rollup_decimal_third", 21),
])
def test_connection_average_probe_uses_governed_redshift_numeric_semantics(source_key, rollup_key, scale):
    """Bug-13408, Bug-13423, Bug-16432: the measured source AVG uses the serving
    widening, and the stored roll-up probe renders through the same boundary."""
    from shared.connection_behaviour import probes_for
    from src.rewrite.dialects import render_behaviour_probe

    probes = {probe.key: probe for probe in probes_for("redshift")}
    rendered = render_behaviour_probe("redshift", probes[source_key].sql)
    average = sqlglot.parse_one(rendered, read="redshift").find(sqlglot.exp.Avg)
    assert isinstance(average.this, sqlglot.exp.Cast)
    assert average.this.to.sql(dialect="postgres") == f"DECIMAL(38, {scale})"
    rollup = render_behaviour_probe("redshift", probes[rollup_key].statement)
    assert sqlglot.parse_one(rollup, read="redshift").find(sqlglot.exp.Div) is not None


def test_integer_typed_average_rollup_promotes_its_numerator():
    from shared.semantic.calculated_expression import weighted_average

    rollup = weighted_average(
        sqlglot.exp.Sum(this=sqlglot.exp.Cast(
            this=sqlglot.exp.column("s"), to=sqlglot.exp.DataType.build("INTEGER"),
        )),
        sqlglot.exp.Sum(this=sqlglot.exp.column("c")),
        input_type="integer",
    )
    assert " * 1.0 / NULLIF(" in render_tree_for_dialect(rollup, "redshift")


def test_arithmetic_probe_measures_guarded_redshift_division():
    from shared.connection_behaviour import probes_for
    from src.rewrite.dialects import render_behaviour_probe

    probe = next(p for p in probes_for("redshift") if p.key == "int_division")
    assert " * 1. / NULLIF(" in probe.sql
    assert " * 1.0 / NULLIF(" in render_behaviour_probe("redshift", probe.sql)


def test_aggregate_filter_becomes_case_inside_the_aggregate():
    out = _redshift(
        "SELECT COUNT(*) FILTER (WHERE a > 1), SUM(x) FILTER (WHERE b), "
        "COUNT(DISTINCT y) FILTER (WHERE c) FROM t"
    )
    assert "FILTER" not in out
    assert "COUNT(CASE WHEN a > 1 THEN 1 END)" in out
    assert "SUM(CASE WHEN b THEN x END)" in out
    assert "COUNT(DISTINCT CASE WHEN c THEN y END)" in out


def test_width_bucket_is_computed_without_the_leader_node_function():
    out = _redshift("SELECT WIDTH_BUCKET(r, 0, 100, 10) FROM t")
    assert "WIDTH_BUCKET" not in out
    assert "FLOOR" in out


def test_iso_weekday_and_iso_year_use_parts_redshift_has():
    out = _redshift("SELECT EXTRACT(ISODOW FROM d), EXTRACT(ISOYEAR FROM d) FROM t")
    assert "ISODOW" not in out and "ISOYEAR" not in out
    assert "EXTRACT(DOW FROM d)" in out
    assert "DATEADD(DAY, 26 - EXTRACT(WEEK FROM d), d)" in out


def test_month_and_year_intervals_become_month_steps():
    out = _redshift(
        "SELECT d + INTERVAL '1 month', d - INTERVAL '2 years', d + INTERVAL '1 DAY' FROM t"
    )
    assert "DATEADD(MONTH, 1, d)" in out
    # Years are counted in months: DATEADD(YEAR) does not clamp 29 February.
    assert "DATEADD(MONTH, -24, d)" in out
    assert "INTERVAL '1 DAY'" in out


def test_string_agg_order_by_is_refused_without_value_domain_proof():
    with pytest.raises(SemanticBindingError, match="STRING_AGG semantics"):
        _redshift("SELECT STRING_AGG(x, ',' ORDER BY y) FROM t")


def test_recursive_cte_gets_the_anchor_column_names():
    out = _redshift(
        "WITH RECURSIVE d AS (SELECT MIN(x) AS n FROM t UNION ALL "
        "SELECT n + 1 FROM d WHERE n < 3) SELECT n FROM d"
    )
    assert out.startswith("WITH RECURSIVE d(n) AS")


def test_regexp_replace_global_flag_maps_to_redshift_arguments():
    out = _redshift("SELECT REGEXP_REPLACE(s, 'a+', ' ', 'g'), REGEXP_REPLACE(s, 'a', 'b', 'gi') FROM t")
    assert "REGEXP_REPLACE(s, 'a+', ' ')" in out
    assert "REGEXP_REPLACE(s, 'a', 'b', 1, 'i')" in out


def test_quantified_array_comparisons_become_chains():
    out = _redshift("SELECT * FROM t WHERE a >= ALL(ARRAY[1, b]) AND s = ANY(ARRAY['x', 'y'])")
    assert "ARRAY" not in out
    assert "(a >= 1 AND a >= b)" in out
    # Redshift's VARCHAR equality ignores trailing blanks; the bytes do not.
    assert "(TO_VARBYTE(s, 'utf8') = TO_VARBYTE('x', 'utf8') OR TO_VARBYTE(s, 'utf8') = TO_VARBYTE('y', 'utf8'))" in out


def test_average_preserves_exact_input_and_distinct_identities():
    out = _redshift("SELECT AVG(x::bigint), AVG(DISTINCT y::numeric(30,20)) FROM t")
    assert "DOUBLE PRECISION" not in out
    assert "DECIMAL(38, 10)" in out
    assert "AVG(DISTINCT CAST(CAST(y AS DECIMAL(30, 20)) AS DECIMAL(38, 24)))" in out


@pytest.mark.parametrize("kind,scale", [
    # Nine digits beside the input's whole digits stay free for the sum.
    ("smallint", 24), ("int", 19), ("bigint", 10), ("numeric(18,2)", 13), ("numeric(2,2)", 29),
    # A wide input keeps four more decimals than its own, or what still fits.
    ("numeric(30,2)", 6), ("numeric(36,2)", 4), ("numeric(37,2)", 3), ("numeric(37,36)", 37),
])
def test_average_leaves_room_for_the_sum_and_nested_averages_keep_the_type(kind, scale):
    out = _redshift(f"SELECT AVG(q.a) FROM (SELECT y, AVG(x::{kind}) AS a FROM t GROUP BY y) q")
    assert out.count(f"DECIMAL(38, {scale})") == 2 and out.count("DECIMAL(38,") == 2


def _held(**types):
    from sqlglot import MappingSchema

    schema = MappingSchema(normalize=False)
    schema.add_table("held", types, dialect="postgres", match_depth=False)
    return schema


@pytest.mark.parametrize("relation,scale", [
    ("(SELECT * FROM held WHERE k = 'a') AS q", 13),
    ("(SELECT h.* FROM held AS h) AS q", 13),
    ("(SELECT k, v FROM held WHERE k = 'a') AS q", 13),
    ("(SELECT * FROM (SELECT * FROM held WHERE k = 'a') AS p) AS q", 13),
    # The inner query's own type counts, not the held column of that name.
    ("(SELECT CAST(v AS DECIMAL(4, 1)) AS v FROM held) AS q", 26),
    ("(SELECT n AS v FROM held) AS q", 19),
])
@pytest.mark.parametrize("column", ["v", "q.v"])
def test_average_over_an_inner_query_uses_the_type_it_projects(relation, scale, column):
    out = _redshift(f"SELECT AVG({column}) FROM {relation}", _held(k="text", v="numeric(18,2)", n="integer"))
    assert out == f"SELECT AVG(CAST(q.v AS DECIMAL(38, {scale}))) FROM {relation}"


@pytest.mark.parametrize("relation", [
    "(SELECT k FROM held) AS q",
    "(SELECT u AS v FROM held) AS q",
    "(SELECT v, n AS v FROM held) AS q",
    "(SELECT v, n FROM held) AS q(n, v)",
    "(SELECT * FROM held CROSS JOIN other) AS q",
])
def test_average_over_an_inner_query_without_a_proven_type_is_refused(relation):
    with pytest.raises(SemanticBindingError, match="known bounded numeric input type"):
        _redshift(f"SELECT AVG(v) FROM {relation}", _held(k="text", v="numeric(18,2)", n="integer"))


@pytest.mark.parametrize("value", ["x", "x::numeric", "x::numeric(38)", "x::numeric(38,0)", "x::numeric(38,20)"])
def test_unknown_or_unwidenable_exact_averages_fail_closed(value):
    with pytest.raises(SemanticBindingError, match="AVG"):
        _redshift(f"SELECT AVG({value}) FROM t")


def test_precision_only_decimal_shape_has_zero_scale_and_validates_bounds():
    from shared.redshift_numeric import _shape

    assert _shape(sqlglot.exp.DataType.build("DECIMAL(10)", dialect="postgres")) == (10, 0)
    assert _shape(sqlglot.exp.DataType.build("DECIMAL(10, 0)", dialect="postgres")) == (10, 0)
    assert _shape(sqlglot.exp.DataType.build("DECIMAL(0)", dialect="postgres")) is None
    assert _shape(sqlglot.exp.DataType.build("DECIMAL(39)", dialect="postgres")) is None
    assert _shape(sqlglot.exp.DataType.build("DECIMAL", dialect="postgres")) is None


@pytest.mark.asyncio
async def test_source_average_without_bounded_input_keeps_binding_message():
    """Bug-13423: the source route keeps its existing Redshift refusal."""
    from label_ids import label_id
    from test_render_golden import FakeDB, _tbl, _col, _meas, _bound, _attach_deployed_shape
    from shared.redshift_numeric import AverageInputNotRepresentable
    from src.rewrite.source_sql import _build_source_sql

    measure = _meas("mean_amount", default_agg="avg", source_column_id=label_id("c-value"))
    bound = _bound(measures=[measure], raw_query="SELECT mean_amount FROM golden")
    db = FakeDB(
        tables=[_tbl(label_id("t-fact"), "avg_inputs", "f")],
        columns=[_col(label_id("c-value"), label_id("t-fact"), "value", "numeric")],
        measures=[measure],
    )
    _attach_deployed_shape(bound, db)
    message = (
        "Redshift does not support AVG without a known bounded numeric input type. "
        "Cast the input to BIGINT, DECIMAL(p,s), or DOUBLE PRECISION explicitly."
    )
    with pytest.raises(SemanticBindingError) as refusal:
        await _build_source_sql(bound, db, target_dialect="redshift")
    assert isinstance(refusal.value, AverageInputNotRepresentable)
    assert str(refusal.value) == message


@pytest.mark.asyncio
async def test_source_average_with_unrepresentable_precision_keeps_binding_message():
    """Bug-13423: a Redshift source retains the precision refusal and message."""
    from shared.redshift_numeric import AverageInputNotRepresentable
    from test_bug_10610_semi_additive_per_date_totals import _source_sql

    message = (
        "Redshift does not support AVG requiring more than 38 decimal digits. "
        "Use a source that supports the required exact numeric precision."
    )
    with pytest.raises(SemanticBindingError) as refusal:
        await _source_sql(
            "SELECT AVG(CAST(flow AS DECIMAL(38,20))) FROM bank",
            dialect="redshift",
        )
    assert isinstance(refusal.value, AverageInputNotRepresentable)
    assert str(refusal.value) == message


def test_float_average_keeps_its_input_type():
    assert "AVG(CAST(x AS DOUBLE PRECISION))" in _redshift("SELECT AVG(x::double precision) FROM t")


def test_regex_substring_keeps_null_when_nothing_matches():
    out = _redshift("SELECT SUBSTRING(x FROM '[0-9]+') FROM t")
    assert out == "SELECT CASE WHEN (x) ~ '[0-9]+' THEN REGEXP_SUBSTR(x, '[0-9]+') END FROM t"


def test_positional_substring_is_unchanged():
    assert _redshift("SELECT SUBSTRING(x FROM 2 FOR 3) FROM t") == "SELECT SUBSTRING(x FROM 2 FOR 3) FROM t"


def test_year_and_month_of_age_are_computed_from_a_month_count():
    out = _redshift("SELECT EXTRACT(YEAR FROM AGE(a, b)), EXTRACT(MONTH FROM AGE(a, b)) FROM t")
    assert "AGE(" not in out
    assert "DATEDIFF(SECOND" not in out
    assert "CAST(CAST((a) AS TIMESTAMP) AS TIME)" in out
    assert ") / 12" in out and ") % 12" in out


@pytest.mark.parametrize("sql, message", [
    ("SELECT AGE(a, b) FROM t", "AGE except"),
    ("SELECT EXTRACT(DAY FROM AGE(a, b)) FROM t", "EXTRACT\\(DAY FROM AGE"),
    ("SELECT SUBSTRING(x FROM '([0-9]+)-') FROM t", "capture group"),
    ("SELECT REGEXP_REPLACE(s, 'a', 'b') FROM t", "first regular-expression match"),
    ("SELECT * FROM t CROSS JOIN LATERAL (SELECT t.a) AS x", "LATERAL"),
    ("SELECT ARRAY_AGG(x) FROM t", "ARRAY_AGG"),
    ("SELECT 5 = ANY('{5,6}'::int[])", "text-form array"),
    ("SELECT 'b' > ANY(ARRAY['a'])", "ordered text comparisons"),
    ("SELECT ROW_NUMBER() OVER (ORDER BY 5 = ANY(ARRAY[]::int[])) FROM t", "constant window"),
    ("SELECT COUNT(*) FROM t GROUP BY ROLLUP((5 = ANY(ARRAY[]::int[])), a)", "constant key in ROLLUP"),
])
def test_forms_redshift_cannot_express_are_refused(sql, message):
    with pytest.raises(SemanticBindingError, match=message):
        _redshift(sql)


def test_other_targets_are_unchanged():
    sql = "SELECT COUNT(*) FILTER (WHERE a > 1) FROM t"
    assert "FILTER" in render_tree_for_dialect(sqlglot.parse_one(sql, read="postgres"), "postgres")


# These are engine-evaluated guards: PostgreSQL is the oracle; the transformed
# Redshift expression uses the common SQL subset for these particular cases.
# This does not claim a live Redshift run.
@pytest.fixture
def pg():
    import os
    import psycopg2

    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("requires the disposable run-like-ci PostgreSQL")
    conn = psycopg2.connect(url.replace("postgresql+asyncpg://", "postgresql://"))
    conn.autocommit = True
    try:
        with conn.cursor() as cursor:
            yield cursor
    finally:
        conn.close()


def _compare_with_postgres(pg, canonical, *, average=False, schema=None):
    pg.execute(canonical)
    expected = pg.fetchall()
    pg.execute(_redshift(canonical, schema))
    actual = pg.fetchall()
    if average:
        # Exact decimal inputs and DISTINCT must survive. PostgreSQL and
        # Redshift choose different output scales for repeating fractions;
        # compare at the precision actually returned by the canonical oracle.
        from decimal import Decimal, localcontext

        with localcontext() as ctx:
            ctx.prec = 80
            actual = [tuple(a.quantize(e) if isinstance(a, Decimal) and isinstance(e, Decimal) else a
                            for a, e in zip(row, want)) for row, want in zip(actual, expected)]
    assert actual == expected
    return actual


@pytest.mark.parametrize("aggregate", ["AVG(x::bigint)", "AVG(DISTINCT x::bigint)"])
def test_filtered_nested_aggregates_are_composed(pg, aggregate):
    _compare_with_postgres(pg, f"SELECT MAX(a) FROM (SELECT {aggregate} FILTER (WHERE keep) AS a "
                           "FROM (VALUES (1,TRUE),(2,TRUE),(2,TRUE),(100,FALSE)) t(x,keep)) q", average=True)
    out = _redshift(f"SELECT {aggregate} FILTER (WHERE keep) FROM t")
    assert "DECIMAL(38, 10)" in out and "CASE WHEN keep" in out
    # The argument itself also needs rewriting, not just the parent aggregate.
    _compare_with_postgres(pg, "SELECT SUM(WIDTH_BUCKET(x,0,10,3)) FILTER (WHERE x > 0) "
                           "FROM (VALUES (1),(5),(9)) t(x)")


@pytest.mark.parametrize("distinct", ["", "DISTINCT "])
@pytest.mark.parametrize("kind,values", [
    ("bigint", "(9007199254740992),(9007199254740993),(9007199254740993),(9007199254740994)"),
    ("numeric(30,20)", "(1234567890.12345678901234567890),(1234567890.12345678901234567892)"),
])
def test_exact_average_values_match_postgres(pg, distinct, kind, values):
    _compare_with_postgres(pg, f"SELECT AVG({distinct}x::{kind}) FROM (VALUES {values}) t(x)", average=True)


@pytest.mark.parametrize("kind", ["numeric(10)", "numeric(10,0)"])
@pytest.mark.parametrize("shape, scale", [
    ("SELECT AVG(x::{kind}) FROM (VALUES (1),(2)) t(x)", 19),
    ("SELECT AVG(q.d) FROM (SELECT x::{kind} AS d FROM (VALUES (1),(2)) t(x)) q", 19),
    ("SELECT AVG(q.d) FROM (SELECT x::{kind} * 1 AS d FROM (VALUES (1),(2)) t(x)) q", 8),
    ("SELECT AVG(x::{kind}) FILTER (WHERE x > 0) FROM (VALUES (1),(2),(-5)) t(x)", 19),
])
def test_precision_only_decimal_average_is_widened_exactly(pg, kind, shape, scale):
    """Bug-12711, Bug-12712: DECIMAL(p) declares scale 0, so it bounds the AVG input."""
    canonical = shape.format(kind=kind)
    assert f"DECIMAL(38, {scale})" in _redshift(canonical)
    _compare_with_postgres(pg, canonical, average=True)


@pytest.mark.parametrize("distinct", ["", "DISTINCT "])
@pytest.mark.parametrize("values", ["(''),('a')", "('a'),('a '),('a  ')", "(NULL),('')"])
def test_string_agg_unsafe_domains_are_refused(pg, distinct, values):
    sql = f"SELECT STRING_AGG({distinct}x, ',' ORDER BY x) FROM (VALUES {values}) t(x)"
    pg.execute(sql)
    assert len(pg.fetchall()) == 1  # valid PostgreSQL, never silently changed
    with pytest.raises(SemanticBindingError, match="empty strings and trailing spaces"):
        _redshift(sql)


@pytest.mark.parametrize("args", [
    "NULL::numeric,0,10,2", "-1,NULL::numeric,10,2", "-1,0,NULL::numeric,2",
    "11,0,10,NULL::int", "-1,0,10,0", "5,0,10,-2", "5,1,1,3",
    "5,NULL::numeric,10,0", "NULL::numeric,1,1,0",
    "0,0,10,3", "3,0,10,3", "10,0,10,3", "11,10,0,3", "0,10,0,3",
    "'NaN'::float8,0,10,3", "'NaN'::numeric,10,0,3", "'Infinity'::float8,0,10,3",
    "0,-2147483647,2147483647,2", "-2147483647,2147483647,-2147483647,2", "0.5,-2147483647,2147483647,2",
    "0::bigint,-9223372036854775807,9223372036854775807,2",
])
def test_bucket_null_validation_and_bounds_match_postgres(pg, args):
    """Bug-12526: NULL, invalid and integer-limit arguments return PostgreSQL's bucket."""
    import psycopg2

    sql = f"SELECT WIDTH_BUCKET({args})"
    try:
        pg.execute(sql)
        expected = pg.fetchall()
    except psycopg2.Error:
        with pytest.raises(psycopg2.Error):
            pg.execute(_redshift(sql))
    else:
        pg.execute(_redshift(sql))
        assert pg.fetchall() == expected


@pytest.mark.parametrize("a,b", [
    ("2024-02-01 00:00:00.1", "2024-01-01 00:00:00.2"),
    ("2024-02-01 00:00:00.2", "2024-01-01 00:00:00.1"),
    ("2025-01-01 00:00:00.000001", "2024-01-01 00:00:00.000002"),
])
@pytest.mark.parametrize("part", ["YEAR", "MONTH"])
@pytest.mark.parametrize("reverse", [False, True])
def test_age_keeps_fractional_timestamp_order(pg, a, b, part, reverse):
    if reverse:
        a, b = b, a
    _compare_with_postgres(pg, f"SELECT EXTRACT({part} FROM AGE('{a}'::timestamp, '{b}'::timestamp))")


@pytest.mark.parametrize("operand", ["NULL", "5"])
@pytest.mark.parametrize("array", ["ARRAY[]::int[]", "'{}'::int[]"])
@pytest.mark.parametrize("word,expected", [("ALL", True), ("ANY", False), ("SOME", False)])
def test_empty_arrays_have_vacuous_boolean_results(pg, operand, array, word, expected):
    sql = f"SELECT {operand} = {word}({array})"
    result = sqlglot.parse_one(_redshift(sql), read="redshift").expressions[0]
    assert isinstance(result, sqlglot.exp.Boolean) and result.this is expected
    pg.execute(_redshift(sql))
    assert pg.fetchall() == [(expected,)]
    _compare_with_postgres(pg, sql)


@pytest.mark.parametrize("args", ["x,1,1,0", "5,lo,1,0", "5,1,hi,0", "5,1,1,n"])
def test_nullable_parameters_precede_invalid_constants(pg, args):
    pg.execute("CREATE TEMP TABLE bucket_nulls(x numeric, lo numeric, hi numeric, n int)")
    pg.execute("INSERT INTO bucket_nulls VALUES (NULL,NULL,NULL,NULL)")
    _compare_with_postgres(pg, f"SELECT WIDTH_BUCKET({args}) FROM bucket_nulls")


def _compare_average_scale_with_postgres(pg, sql, expected_result=None, rendered_sql=None, *,
                                         component_extract=False):
    """Model Redshift AVG's retained argument scale using real PG decimals.

    This catches an unwidened decimal even though PG's own AVG returns extra
    scale. It is a contract guard, not evidence of execution on Redshift.
    """
    from sqlglot.optimizer.annotate_types import annotate_types

    pg.execute(sql)
    expected = pg.fetchall()
    if expected_result is not None:
        assert expected == expected_result
    tree = annotate_types(sqlglot.parse_one(rendered_sql or _redshift(sql), read="redshift"), dialect="redshift")
    for avg in list(tree.find_all(sqlglot.exp.Avg)):
        value = avg.this.expressions[0] if isinstance(avg.this, sqlglot.exp.Distinct) else avg.this
        dtype = value.type
        assert dtype is not None and dtype.is_type("decimal")
        target = avg.parent if isinstance(avg.parent, sqlglot.exp.Window) else avg
        target.replace(sqlglot.exp.Cast(this=target.copy(), to=dtype.copy()))
    if component_extract:
        tree = _postgres_with_component_extract(tree)
    pg.execute(tree.sql("postgres"))
    assert pg.fetchall() == expected


@pytest.mark.parametrize("distinct", ["", "DISTINCT "])
@pytest.mark.parametrize("filtered", [False, True])
def test_rounded_decimal_average_retains_fraction(pg, distinct, filtered):
    filter_sql = " FILTER (WHERE keep)" if filtered else ""
    sql = (f"SELECT AVG({distinct}ROUND(x::numeric(4,2),2)){filter_sql} "
           "FROM (VALUES (1.01,TRUE),(1.02,TRUE),(1.01,TRUE),(1.02,TRUE),(1.03,FALSE)) t(x,keep)")
    _compare_average_scale_with_postgres(pg, sql)


@pytest.mark.parametrize("value,values", [
    ("x::numeric(10,8) * y::numeric(10,8)", "(99,99),(98,98)"),
    ("x::numeric(4,2) + y::numeric(4,2)", "(99.99,99.99),(99.98,99.98)"),
    ("x::numeric(4,2) - y::numeric(4,2)", "(99.99,-99.99),(99.98,-99.98)"),
    ("x::numeric(4,2) / y::numeric(4,2)", "(99,0.01),(98,0.01)"),
    ("9223372036854775807", "(1,1),(2,2)"),
    ("9007199254740993 + x::bigint", "(1,1),(2,2)"),
])
def test_average_full_expression_range_matches_postgres(pg, value, values):
    _compare_average_scale_with_postgres(pg, f"SELECT AVG({value}) FROM (VALUES {values}) t(x,y)")


@pytest.mark.parametrize("bound", ["Infinity", "-Infinity", "NaN"])
@pytest.mark.parametrize("side", ["low", "high"])
@pytest.mark.parametrize("operand", ["-1::double precision", "NULL::double precision"])
def test_bucket_nonfinite_bounds_validate_after_null(pg, bound, side, operand):
    import psycopg2

    lo, hi = (f"'{bound}'::double precision", "10") if side == "low" else ("0", f"'{bound}'::double precision")
    sql = f"SELECT WIDTH_BUCKET({operand},{lo},{hi},3)"
    if operand.startswith("NULL"):
        _compare_with_postgres(pg, sql)
    else:
        with pytest.raises(psycopg2.Error):
            pg.execute(sql)
        with pytest.raises(psycopg2.Error):
            pg.execute(_redshift(sql))


@pytest.mark.parametrize("array", ["(ARRAY[])::int[]", "((ARRAY[])::int[])::int[]", "(('{}')::int[])::int[]", "(ARRAY[]::text[])::int[]"])
@pytest.mark.parametrize("operand", ["NULL", "5"])
@pytest.mark.parametrize("word", ["ALL", "ANY", "SOME"])
def test_empty_array_wrappers_match_postgres(pg, array, operand, word):
    _compare_with_postgres(pg, f"SELECT {operand} = {word}({array})")


@pytest.mark.parametrize("word", ["ALL", "ANY", "SOME"])
@pytest.mark.parametrize("operand", ["CAST('bad' AS integer)", "1/0", "CAST('bad' AS integer) + 1",
                                     "-(CAST('-2147483648' AS integer))"])
def test_empty_array_does_not_erase_scalar_error(pg, word, operand):
    import psycopg2

    sql = f"SELECT {operand} = {word}('{{}}'::integer[])"
    with pytest.raises(psycopg2.Error):
        pg.execute(sql)
    with pytest.raises(SemanticBindingError, match="scalar operand"):
        _redshift(sql)


@pytest.mark.parametrize("word", ["ALL", "ANY", "SOME"])
def test_empty_array_does_not_erase_operator_type_validation(pg, word):
    import psycopg2

    sql = f"SELECT 5 = {word}('{{}}'::text[])"
    with pytest.raises(psycopg2.Error):
        pg.execute(sql)
    with pytest.raises(SemanticBindingError, match="type validation"):
        _redshift(sql)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,values", [
    ("double precision", "(1.01),(1.02),(NULL)"),
    ("bigint", "(9007199254740992),(9007199254740993),(NULL)"),
    ("numeric(10,2)", "(1.01),(1.02),(NULL)"),
])
async def test_model_default_average_uses_deployed_type(pg, kind, values):
    from label_ids import label_id
    from test_render_golden import FakeDB, _tbl, _col, _meas, _bound, _attach_deployed_shape
    from src.rewrite.source_sql import _build_source_sql

    measure = _meas("mean_amount", default_agg="avg", source_column_id=label_id("c-value"))
    bound = _bound(measures=[measure], raw_query="SELECT mean_amount FROM golden")
    db = FakeDB(tables=[_tbl(label_id("t-fact"), "avg_inputs", "f")],
                columns=[_col(label_id("c-value"), label_id("t-fact"), "value", kind)], measures=[measure])
    _attach_deployed_shape(bound, db)
    db.columns[0].data_type = "text"  # Unpublished draft edits cannot change serving types.
    pg.execute(f"CREATE TEMP TABLE avg_inputs(value {kind})")
    pg.execute(f"INSERT INTO avg_inputs VALUES {values}")
    canonical = await _build_source_sql(bound, db, target_dialect="postgres")
    rendered = await _build_source_sql(bound, db, target_dialect="redshift")
    if kind == "double precision":
        assert "DECIMAL" not in rendered
    else:
        assert "DECIMAL(38," in rendered
    pg.execute(canonical)
    expected = pg.fetchall()
    pg.execute(rendered)
    assert pg.fetchall() == expected


@pytest.mark.parametrize("value", ["SQRT(x::double precision)", "POWER(x::double precision, 2)"])
def test_floating_function_averages_remain_supported(pg, value):
    _compare_with_postgres(pg, f"SELECT AVG({value}) FROM (VALUES (4),(16)) t(x)")
    assert "DECIMAL" not in _redshift(f"SELECT AVG({value}) FROM t")


@pytest.mark.parametrize("value", ["SIGN(x::numeric(4,2))", "GREATEST(ROUND(x::numeric(4,2),2),0)"])
def test_nested_numeric_function_averages_keep_fraction(pg, value):
    _compare_average_scale_with_postgres(pg, f"SELECT AVG({value}) FROM (VALUES (1.01),(2.02),(-1.01),(-2.02)) t(x)")


@pytest.mark.parametrize("value,values", [
    ("ROUND(x::numeric(4,2),2)", "(1.01,1),(1.02,1)"),
    ("x::numeric(10,8)*y::numeric(10,8)", "(99,99),(98,98)"),
])
@pytest.mark.parametrize("derived", ["SELECT AVG(q.v) FROM ({inner}) q",
                                     "WITH q AS ({inner}) SELECT AVG(q.v) FROM q"])
def test_derived_numeric_types_reach_outer_average(pg, value, values, derived):
    inner = f"SELECT {value} AS v FROM (VALUES {values}) t(x,y)"
    _compare_average_scale_with_postgres(pg, derived.format(inner=inner))


@pytest.mark.parametrize("value,expected", [
    ("0.01", "0.01"), ("-0.01", "-0.01"), ("0.001", "0.001"),
    ("0.01 + 0.02", "0.03"), ("x::numeric(10,2)*0.01", "1.5"),
    ("x::numeric(10,2)*-0.01", "-1.5"),
])
@pytest.mark.parametrize("derived", ["SELECT AVG({value}) FROM {source}",
    "SELECT AVG(q.v) FROM (SELECT {value} AS v FROM {source}) q",
    "WITH q AS (SELECT {value} AS v FROM {source}) SELECT AVG(q.v) FROM q"])
def test_fractional_literal_averages(pg, value, expected, derived):
    from decimal import Decimal

    sql = derived.format(value=value, source="(VALUES (100),(200)) t(x)")
    _compare_average_scale_with_postgres(pg, sql, [(Decimal(expected),)])


@pytest.mark.parametrize("value,source,expected", [
    ("LENGTH(name)", "(VALUES ('a'),('bb')) t(name)", "1.5"),
    ("EXTRACT(YEAR FROM d::timestamp)", "(VALUES ('2023-01-01'),('2024-01-01')) t(d)", "2023.5"),
    ("SUM(x::int)", "(VALUES (1,1),(2,1),(4,2)) t(x,y) GROUP BY y", "3.5"),
    ("COUNT(*)", "(VALUES (1,1),(2,1),(4,2)) t(x,y) GROUP BY y", "1.5"),
])
@pytest.mark.parametrize("derived", ["SELECT AVG(q.v) FROM ({inner}) q",
                                      "WITH q AS ({inner}) SELECT AVG(q.v) FROM q"])
def test_numeric_function_averages(pg, value, source, expected, derived):
    from decimal import Decimal

    inner = f"SELECT {value} AS v FROM {source}"
    _compare_average_scale_with_postgres(pg, derived.format(inner=inner), [(Decimal(expected),)])


@pytest.mark.parametrize("value,source,expected", [
    ("LENGTH(name)", "(VALUES ('a'),('bb')) t(name)", "1.5"),
    ("EXTRACT(YEAR FROM d::timestamp)", "(VALUES ('2023-01-01'),('2024-01-01')) t(d)", "2023.5"),
])
def test_scalar_function_averages(pg, value, source, expected):
    from decimal import Decimal

    _compare_average_scale_with_postgres(pg, f"SELECT AVG({value}) FROM {source}", [(Decimal(expected),)])


@pytest.mark.parametrize("filtered", [False, True])
def test_grouped_sum_window_average(pg, filtered):
    from decimal import Decimal

    clause = " FILTER (WHERE keep)" if filtered else ""
    sql = (f"SELECT AVG(SUM(x::int){clause}) OVER () FROM "
           "(VALUES (1,1,true),(2,1,true),(999,1,false),(4,2,true),(999,2,false)) t(x,y,keep) "
           "WHERE keep OR " + ("true" if filtered else "false") + " GROUP BY y")
    _compare_average_scale_with_postgres(pg, sql, [(Decimal("3.5"),)] * 2)


def test_timestamptz_extract_keeps_floating_return_type(pg):
    sql = "SELECT AVG(EXTRACT(YEAR FROM d::timestamptz)) FROM (VALUES ('2023-01-01'),('2024-01-01')) t(d)"
    assert "DECIMAL" not in _redshift(sql)
    _compare_with_postgres(pg, sql)


@pytest.mark.parametrize("kind,values,expected", [
    ("int", "(1,1),(2,1),(2,2),(3,2)", "2"),
    ("numeric(10,2)", "(1.01,1),(1.02,1),(2.01,2),(2.02,2)", "1.515"),
    ("bigint", "(9007199254740992,1),(9007199254740993,1),(9007199254740994,2),(9007199254740995,2)",
     "9007199254740993.5"),
])
@pytest.mark.parametrize("derived", ["SELECT AVG(q.a) FROM ({inner}) q",
    "WITH q AS ({inner}) SELECT AVG(q.a) FROM q",
    "SELECT AVG(q.a) FILTER (WHERE q.y <= 2) FROM ({inner}) q",
    "WITH q AS ({inner}) SELECT AVG(q.a) FILTER (WHERE q.y <= 2) FROM q"])
def test_average_of_grouped_averages(pg, kind, values, expected, derived):
    from decimal import Decimal

    if "FILTER" in derived:
        values += ",(999,3),(999,3)"
    inner = f"SELECT y, AVG(x::{kind}) AS a FROM (VALUES {values}) t(x,y) GROUP BY y"
    _compare_average_scale_with_postgres(pg, derived.format(inner=inner), [(Decimal(expected),)])


@pytest.mark.parametrize("value", ["ROUND(q.a,0)", "FLOOR(q.a)", "CEIL(q.a)"])
def test_rounding_does_not_reuse_average_range(pg, value):
    from decimal import Decimal

    sql = f"SELECT AVG({value}) FROM (SELECT AVG(x::numeric(4,2)) AS a FROM (VALUES (99.99),(99.99)) t(x)) q"
    pg.execute(sql)
    assert pg.fetchall() == [(Decimal("100" if value != "FLOOR(q.a)" else "99"),)]
    with pytest.raises(SemanticBindingError, match="38 decimal digits"):
        _redshift(sql)


@pytest.mark.parametrize("word", ["ALL", "ANY", "SOME"])
@pytest.mark.parametrize("comparison", [
    "NULL = {word}('{{}}'::json[])",
    "NULL <> {word}('{{}}'::json[])",
    "NULL = {word}(ARRAY[])",
    "1 = {word}(ARRAY[])",
    "NULL = {word}('{{}}'::varchar(0)[])",
    "1 = {word}('{{}}'::numeric(0,0)[])",
    "1 = {word}(('{{}}'::date[])::int[])",
    "NULL = {word}(('{{}}'::date[])::int[])",
    "1 = {word}((('{{}}'::int[])::date[])::int[])",
    "'x' = {word}('{{}}'::int[])",
    "'5.0' = {word}(ARRAY[]::int[])",
    "NULL::int = {word}('{{}}'::text[])",
    "NULL::numeric(0,0) = {word}('{{}}'::int[])",
    "NULL::numeric(0,0) = {word}(ARRAY[]::int[])",
])
def test_empty_array_preserves_all_type_validation(pg, word, comparison):
    import psycopg2

    sql = "SELECT " + comparison.format(word=word)
    with pytest.raises(psycopg2.Error):
        pg.execute(sql)
    with pytest.raises(SemanticBindingError, match="type validation"):
        _redshift(sql)


@pytest.mark.parametrize("word", ["ALL", "ANY", "SOME"])
@pytest.mark.parametrize("comparison", [
    "NULL = {word}('{{}}'::text[])", "NULL = {word}((('{{}}'::int[])::text[])::int[])",
    "'a' = {word}('{{}}'::text[])", "NULL::int = {word}('{{}}'::int[])", "NULL::text = {word}(ARRAY[]::text[])",
    "'5' = {word}('{{}}'::int[])", "' 5 ' = {word}(ARRAY[]::bigint[])", "'-1.5e2' = {word}('{{}}'::numeric[])",
    "NULL::numeric(10,2) = {word}('{{}}'::int[])", "NULL::numeric(10,2) = {word}(ARRAY[]::int[])",
])
def test_valid_null_text_and_typed_null_comparisons(pg, word, comparison):
    """Bug-12529: operands PostgreSQL resolves without evaluation fold to its result."""
    _compare_with_postgres(pg, "SELECT " + comparison.format(word=word))


def _install_byte_conversion(pg):
    pg.execute("CREATE SCHEMA IF NOT EXISTS redshift_functions")
    pg.execute("CREATE OR REPLACE FUNCTION redshift_functions.to_varbyte(value text, encoding text) RETURNS bytea "
               "LANGUAGE sql IMMUTABLE AS $$ SELECT convert_to(value, encoding) $$")
    pg.execute("SET search_path TO public, redshift_functions")


def _compare_typed_columns_with_postgres(pg, comparison, sql="SELECT {comparison}, e.i FROM typed_cmp AS e ORDER BY e.i",
                                         dialect="redshift", empty=False):
    """Valid PostgreSQL returns the same rows; invalid PostgreSQL is refused.
    ``empty`` runs both over the same table without rows.

    Redshift's TO_VARBYTE(text, 'utf8') runs as PostgreSQL's convert_to: both
    are the text's UTF-8 bytes."""
    import psycopg2

    pg.execute("DROP TABLE IF EXISTS pg_temp.typed_cmp")
    pg.execute("CREATE TEMP TABLE typed_cmp(i int, n numeric(10,2), s text)")
    pg.execute("INSERT INTO typed_cmp VALUES (1, 1.5, 'a'), (NULL, NULL, NULL), (7, 6.5, 'b'), "
               "(2, 2.5, 'a '), (3, 3.5, 'a  '), (4, 4.5, ''), (5, 5.5, ' ')")
    if empty:
        pg.execute("DELETE FROM typed_cmp")
    _install_byte_conversion(pg)
    schema = MappingSchema({"typed_cmp": {"i": "int", "n": "decimal(10,2)", "s": "text"}}, dialect="postgres")
    sql = sql.format(comparison=comparison)
    try:
        pg.execute(sql)
    except psycopg2.Error:
        with pytest.raises(SemanticBindingError, match="type validation|element conversions|comparable scalar"):
            render_tree_for_dialect(sqlglot.parse_one(sql, read="postgres"), dialect, schema=schema)
        return None
    expected = pg.fetchall()
    rendered = render_tree_for_dialect(sqlglot.parse_one(sql, read="postgres"), dialect, schema=schema)
    pg.execute(rendered)
    assert pg.fetchall() == expected
    return sqlglot.parse_one(rendered, read=dialect)


@pytest.mark.parametrize("word", ["ALL", "ANY", "SOME"])
@pytest.mark.parametrize("comparison", [
    "e.i = {word}('{{}}'::int[])", "e.n > {word}(ARRAY[]::numeric[])", "e.s = {word}('{{}}'::text[])",
    "e.s = {word}('{{}}'::int[])", "e.i = {word}('{{}}'::text[])",
    "RANK() OVER (ORDER BY e.i = {word}('{{}}'::int[]))",
    "RANK() OVER (ORDER BY 5 = {word}('{{}}'::int[]))",
    "RANK() OVER (ORDER BY 'a' = {word}('{{}}'::text[]))",
    "RANK() OVER (ORDER BY NULL = {word}('{{}}'::int[]))",
    "RANK() OVER (ORDER BY NULL::int = {word}(ARRAY[]::int[]))",
    "RANK() OVER (PARTITION BY NULL::int = {word}('{{}}'::int[]) ORDER BY e.n)",
    "RANK() OVER (ORDER BY NULL::int = {word}('{{}}'::int[]), e.n)",
])
def test_empty_arrays_over_typed_columns_match_postgres(pg, word, comparison):
    """Bugs 12529/17069/17080: a typed empty array keeps PostgreSQL's vacuous
    result, NULL rows included, and its operator type validation. Folded into
    a window key, every row stays a peer, and no window key is a constant:
    Redshift refuses a constant PARTITION BY or window ORDER BY expression."""
    rendered = _compare_typed_columns_with_postgres(pg, comparison.format(word=word))
    for window in (rendered.find_all(sqlglot.exp.Window) if rendered is not None else ()):
        order = window.args.get("order")
        keys = [*(window.args.get("partition_by") or []), *(k.this for k in (order.expressions if order else []))]
        assert keys and all(key.find(sqlglot.exp.Column) is not None for key in keys)


@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*), MIN(e.i) FROM typed_cmp AS e GROUP BY 5 = ANY('{{}}'::int[])",
    "SELECT COUNT(*) FROM typed_cmp AS e GROUP BY NULL::text = ALL('{{}}'::text[]), e.i ORDER BY 1",
    "SELECT e.i FROM typed_cmp AS e ORDER BY NULL = ANY('{{}}'::int[]), e.i",
    "SELECT e.i FROM typed_cmp AS e WHERE e.i < 3 ORDER BY 'a' = SOME(ARRAY[]::text[])",
    "SELECT COUNT(*) FROM typed_cmp AS e GROUP BY e.i = ANY(ARRAY[]::int[])",
    "SELECT COUNT(*) FROM typed_cmp AS e WHERE e.i > 100 GROUP BY e.i = ALL('{{}}'::int[])",
    "SELECT COUNT(*) FROM typed_cmp AS e GROUP BY e.s = SOME(ARRAY[]::text[])",
    "SELECT COUNT(*) FROM typed_cmp AS e GROUP BY -e.n = ANY(ARRAY[]::numeric[])",
    "SELECT RANK() OVER (ORDER BY e.i = ANY(ARRAY[]::int[])) FROM typed_cmp AS e",
    "SELECT RANK() OVER (ORDER BY e.n > ALL('{{}}'::numeric[])) FROM typed_cmp AS e",
    *(shape.replace("{word}", word) for word in ("ALL", "ANY", "SOME") for shape in [
        "SELECT COUNT(*) FROM typed_cmp AS e GROUP BY 5 = {word}(ARRAY[]::int[])",
        "SELECT COUNT(*) FROM typed_cmp AS e GROUP BY NULL::int = {word}(ARRAY[]::int[]) HAVING COUNT(*) > 1",
        "SELECT RANK() OVER (ORDER BY 5 = {word}(ARRAY[]::int[])) FROM typed_cmp AS e",
        "SELECT MOD(e.i, 2), RANK() OVER (ORDER BY 5 = {word}(ARRAY[]::int[])) FROM typed_cmp AS e "
        "GROUP BY MOD(e.i, 2) ORDER BY 1",
        "SELECT MOD(e.i, 2), ROW_NUMBER() OVER (PARTITION BY MOD(e.i, 2) ORDER BY NULL = {word}(ARRAY[]::int[])) "
        "FROM typed_cmp AS e GROUP BY MOD(e.i, 2) ORDER BY 1",
        "SELECT SUM(e.i) OVER (ORDER BY 5 = {word}(ARRAY[]::int[])), DENSE_RANK() OVER (PARTITION BY e.s "
        "ORDER BY 'a' = {word}(ARRAY[]::text[])) FROM typed_cmp AS e",
    ]),
])
@pytest.mark.parametrize("dialect", ["redshift", "snowflake"])
@pytest.mark.parametrize("empty", [False, True])
def test_empty_arrays_folded_into_grouping_and_order_match_postgres(pg, sql, dialect, empty):
    """Bugs 17080/17102/17113: PostgreSQL and Redshift refuse a constant GROUP
    BY or ORDER BY item, so a folded empty-array comparison must not leave
    one, including when it is the only key and no column of the same rows
    exists (one group for any rows, none for no rows; every row a window
    peer), and when the only grouped value is an expression (MOD(e.i, 2))."""
    _compare_typed_columns_with_postgres(pg, "", sql=sql, dialect=dialect, empty=empty)


@pytest.mark.parametrize("word", ["ALL", "ANY", "SOME"])
@pytest.mark.parametrize("comparison", [
    "5 = {word}(ARRAY[5,6]::int[])", "7 = {word}(ARRAY[5,6.5]::int[])",
    "6.5 = {word}((ARRAY[1.5,6.5]::int[])::numeric[])", "e.i = {word}(ARRAY[1,NULL]::bigint[])",
    "e.n >= {word}(ARRAY[e.i,2]::numeric[])", "e.s = {word}(ARRAY['a','b']::text[])",
    "9007199254740993 = {word}(ARRAY[9007199254740992]::double precision[])",
    "e.s = {word}(ARRAY[1]::int[])", "1 = {word}(ARRAY[1]::text[])",
    "1 = {word}(ARRAY[3000000000]::int[])", "1 = {word}(ARRAY['x']::int[])",
    "5 = {word}(ARRAY[5::int, 6::int]::int[])", "5 = {word}(ARRAY[NULL::int, 5]::int[])",
    "5 = {word}(ARRAY[NULL::int]::int[])", "7 = {word}(ARRAY[6.5::numeric]::int[])",
    "2 = {word}(ARRAY['1.5'::numeric, -(2.5::numeric)]::int[])", "1 = {word}(ARRAY['x'::int])",
    "'5' = {word}(ARRAY[5,6]::int[])", "'x' = {word}(ARRAY[5,6])", "e.s = {word}(ARRAY[5,6])",
    "1 = {word}(ARRAY[-(2147483648::int)])", "1 = {word}(ARRAY[(-2147483648)::int])",
    "2147483648 = {word}(ARRAY[-(CAST('-2147483648' AS int)), 0::numeric]::numeric[])",
    "9223372036854775808 = {word}(ARRAY[-(CAST('-9223372036854775808' AS bigint)), 0]::numeric[])",
    "2147483648 = {word}(ARRAY[-(CAST('-2147483648' AS numeric)), 0::numeric]::numeric[])",
    "1 = {word}(ARRAY[- -2147483648]::bigint[])", "1 = {word}(ARRAY[-(NULL::int), 1]::int[])",
    "CAST(2147483648 AS int) = {word}(ARRAY[2147483648::bigint]::bigint[])",
    "CAST(32768 AS smallint) = {word}(ARRAY[32768::int]::int[])",
    "CAST(9223372036854775808 AS bigint) = {word}(ARRAY[9223372036854775808::numeric]::numeric[])",
    "CAST(2147483647 AS int) = {word}(ARRAY[2147483647::bigint]::bigint[])",
    "CAST(32767 AS smallint) = {word}(ARRAY[32767::int])",
    "CAST(9223372036854775807 AS bigint) = {word}(ARRAY[9223372036854775807::numeric]::numeric[])",
    "CAST('2.5' AS int) = {word}(ARRAY[3]::int[])", "CAST(2.5 AS int) = {word}(ARRAY[3]::int[])",
    "CAST(1.235 AS numeric(10,2)) = {word}(ARRAY[1.24]::numeric[])",
    "CAST(123 AS numeric(2,0)) = {word}(ARRAY[1]::numeric[])",
    "CAST('abc' AS varchar(2)) = {word}(ARRAY['ab']::text[])",
    "- -2147483648 = {word}(ARRAY[]::bigint[])", "CAST(5 AS int) = {word}(ARRAY[]::bigint[])",
])
def test_cast_literal_arrays_match_postgres(pg, word, comparison):
    """Bugs 17072/17081/17082: element conversions survive the comparison
    chain in PostgreSQL's order (element casts, the common type, the array
    casts), including rounding, signs and NULL elements; a text literal scalar
    is read as the element type; a conversion or comparison PostgreSQL
    rejects is refused (Bugs 17101/17103: an overflowing negation of a typed
    value, an overflowing or invalid scalar cast), also behind an array cast."""
    _compare_typed_columns_with_postgres(pg, comparison.format(word=word))


@pytest.mark.parametrize("digits", [28, 29, 38])
@pytest.mark.parametrize("sign", ["", "-"])
@pytest.mark.parametrize("array", ["ARRAY[{v}]::numeric[]", "ARRAY[{v}]", "(ARRAY[{v}]::numeric[])::numeric[]"])
def test_exact_decimal_array_values_keep_every_digit(pg, digits, sign, array):
    """Bug-17083: a wide exact number equals itself in a cast array; the
    conversion uses no rounding context. An oversized integer conversion is
    refused, not an internal error."""
    value = sign + "1234567890" * 4
    value = value[:digits + len(sign)]
    rendered = _compare_typed_columns_with_postgres(
        pg, f"{value}::numeric = ANY({array.format(v=value)}) AND {value} = ALL({array.format(v=value)})")
    assert rendered is not None
    _compare_typed_columns_with_postgres(pg, f"1 = ANY(ARRAY[{value}]::int[])")


@pytest.mark.parametrize("word", ["ALL", "ANY", "SOME"])
@pytest.mark.parametrize("comparison", [
    "e.s = {word}(ARRAY['a']::text[])", "e.s <> {word}(ARRAY['a', NULL])",
    "e.s = {word}(ARRAY['a ', ''])", "e.s <> {word}(ARRAY[' ', e.s]::text[])", "'a ' = {word}(ARRAY[e.s])",
])
def test_text_arrays_keep_trailing_blanks_distinct(pg, word, comparison):
    """Bug-17084: PostgreSQL text equality distinguishes 'a', 'a ' and 'a  ';
    Redshift's VARCHAR equality does not. No lowered text equality is left
    to Redshift's own rule: each compares the UTF-8 bytes."""
    rendered = _compare_typed_columns_with_postgres(pg, comparison.format(word=word))
    for compared in rendered.selects[0].find_all(sqlglot.exp.EQ, sqlglot.exp.NEQ):
        sides = (compared.this, compared.expression)
        if not any(isinstance(side.unnest(), (sqlglot.exp.Null, sqlglot.exp.Cast)) for side in sides):
            assert all(side.sql("redshift").upper().startswith("TO_VARBYTE(") for side in sides)


@pytest.mark.parametrize("sql", [
    "SELECT WIDTH_BUCKET(RANDOM(), 0.25, 0.75, 10) FROM t",
    "SELECT WIDTH_BUCKET(x, RANDOM(), 1, 10) FROM t",
    "SELECT EXTRACT(YEAR FROM AGE(TIMESTAMP '2026-01-01' + RANDOM() * INTERVAL '1 day', a)) FROM t",
    "SELECT SUBSTRING(CAST(RANDOM() AS TEXT) FROM '[0-9]') FROM t",
    "SELECT EXTRACT(MILLISECONDS FROM TIMESTAMP '2026-01-01' + RANDOM() * INTERVAL '1 second') FROM t",
])
def test_lowerings_that_repeat_an_operand_refuse_volatile_operands(sql):
    """Bug-17085: these lowerings evaluate an operand several times, where
    PostgreSQL evaluates it once; independent draws could give an impossible
    bucket (-4 for WIDTH_BUCKET(x, 0.25, 0.75, 10))."""
    with pytest.raises(SemanticBindingError, match="volatile"):
        _redshift(sql)


@pytest.mark.parametrize("dialect", ["redshift", "snowflake"])
@pytest.mark.parametrize("comparison, message", [
    # Snowflake's element-type proof can refuse the untyped draw first; both
    # refusals keep the draw out of the chain.
    ("RANDOM() > ALL(ARRAY[0.25,0.75])", "volatile|proven scalar"),
    ("RANDOM() < ANY(ARRAY[0.25,0.75]::numeric[])", "volatile|proven scalar"),
    ("5 = ANY(ARRAY[1, 1/0])", "evaluated array elements"),
    # PostgreSQL raises "out of range" for these conversions; a wider source
    # integer would compare them successfully.
    # Snowflake's element-type proof refuses the text-to-integer cast first.
    ("2147483648 = ANY(ARRAY[-(CAST('-2147483648' AS int)), 0::numeric]::numeric[])",
     "element conversions|text-to-numeric conversions"),
    ("CAST(2147483648 AS int) = ANY(ARRAY[2147483648::bigint]::bigint[])", "comparable scalar"),
    ("CAST(32768 AS smallint) = ANY(ARRAY[32768::int]::int[])", "comparable scalar"),
    ("CAST(9223372036854775808 AS bigint) = ANY(ARRAY[9223372036854775808::numeric]::numeric[])",
     "comparable scalar"),
])
def test_comparison_chains_neither_repeat_nor_skip_evaluation(dialect, comparison, message):
    """A chain evaluates the scalar once per element and may stop early: a
    volatile scalar or an evaluated element would change the result or hide
    PostgreSQL's error."""
    with pytest.raises(SemanticBindingError, match=message):
        render_tree_for_dialect(sqlglot.parse_one(f"SELECT {comparison}", read="postgres"), dialect)


@pytest.mark.parametrize("declared, value, comparison", [
    ("bigint", 32768, "CAST(e.v AS smallint) = {word}(ARRAY[32768::int]::int[])"),
    ("bigint", 32767, "CAST(e.v AS smallint) = {word}(ARRAY[32767::int]::int[])"),
    ("bigint", -32769, "CAST(e.v AS smallint) = {word}(ARRAY[-32769, 1])"),
    ("bigint", 32768, "ABS(CAST(e.v AS smallint)) = {word}(ARRAY[1, 2])"),
    ("numeric(10,1)", 32767.5, "CAST(e.v AS smallint) <> {word}(ARRAY[1, 2]::int[])"),
    ("numeric(10,1)", 32767.4, "CAST(e.v AS smallint) <> {word}(ARRAY[1, 2]::int[])"),
    ("bigint", 2147483648, "CAST(e.v AS int) = {word}(ARRAY[2147483648::bigint]::bigint[])"),
    ("bigint", 2147483647, "CAST(e.v AS int) = {word}(ARRAY[2147483647::bigint]::bigint[])"),
    ("numeric(20,0)", 9223372036854775808, "CAST(e.v AS bigint) > {word}(ARRAY[1, 2]::numeric[])"),
    ("numeric(20,0)", 9223372036854775807, "CAST(e.v AS bigint) > {word}(ARRAY[1, 2]::numeric[])"),
    ("int", -2147483648, "-(e.v) = {word}(ARRAY[2147483648::bigint]::bigint[])"),
    ("int", -2147483648, "CAST(-(e.v) AS bigint) = {word}(ARRAY[2147483648])"),
    ("int", -2147483647, "-(e.v) = {word}(ARRAY[2147483647::bigint]::bigint[])"),
    ("bigint", -2147483648, "-(e.v) = {word}(ARRAY[2147483648])"),
    ("int", 7, "CAST(e.v AS bigint) = {word}(ARRAY[7, 8])"),
    ("double precision", 2.5, "CAST(e.v AS int) = {word}(ARRAY[2, 3])"),
    ("text", "7", "CAST(e.v AS int) = {word}(ARRAY[7]::int[])"),
])
@pytest.mark.parametrize("word", ["ALL", "ANY"])
def test_snowflake_integer_scalars_keep_postgres_ranges(pg, declared, value, comparison, word):
    """Bugs 17103/17114: Snowflake's SMALLINT, INTEGER and BIGINT are all
    NUMBER(38,0), so a narrowing cast of a column or a negation of a typed
    integer must keep PostgreSQL's range error instead of comparing; NULL
    rows and in-range values compare as in PostgreSQL. A scalar integer cast
    from floating point or text, which rounds or parses differently there,
    is refused. The rendered SQL runs with every integer type, the table's
    included, widened to NUMERIC(38,0), as Snowflake declares it."""
    import psycopg2

    pg.execute("DROP TABLE IF EXISTS pg_temp.int_cmp")
    pg.execute(f"CREATE TEMP TABLE int_cmp(v {declared})")
    pg.execute("INSERT INTO int_cmp VALUES (%s), (NULL)", (value,))
    sql = f"SELECT {comparison.format(word=word)} FROM int_cmp AS e ORDER BY e.v"
    schema = MappingSchema({"int_cmp": {"v": declared}}, dialect="postgres")
    if declared in ("double precision", "text"):
        with pytest.raises(SemanticBindingError, match="integer conversion|text-to-numeric"):
            render_tree_for_dialect(sqlglot.parse_one(sql, read="postgres"), "snowflake", schema=schema)
        return
    rendered = sqlglot.parse_one(
        render_tree_for_dialect(sqlglot.parse_one(sql, read="postgres"), "snowflake", schema=schema),
        read="snowflake")
    for dtype in list(rendered.find_all(sqlglot.exp.DataType)):
        if dtype.is_type("smallint", "int", "bigint"):
            dtype.replace(sqlglot.exp.DataType.build("decimal(38,0)"))
    try:
        pg.execute(sql)
        expected = pg.fetchall()
    except psycopg2.Error as error:
        assert "out of range" in str(error)
        expected = None
    if declared in ("smallint", "int", "bigint"):
        pg.execute("ALTER TABLE int_cmp ALTER COLUMN v TYPE numeric(38,0)")
    if expected is None:
        with pytest.raises(psycopg2.Error, match="out of range"):
            pg.execute(rendered.sql("postgres"))
        return
    pg.execute(rendered.sql("postgres"))
    assert pg.fetchall() == expected


@pytest.mark.asyncio
@pytest.mark.real_snapshot_resolver
async def test_refreshed_decimal_survives_persistence_and_deploy(pg, monkeypatch, tenant_schema_pool):
    """Real catalogue -> stored column -> saved/deployed snapshot -> AVG value.

    The pool adapter serves Redshift catalogue requests from real PostgreSQL
    metadata. ORM persistence, snapshot serialisation, hydration and query
    rendering run through the product paths.
    """
    import os
    from contextlib import asynccontextmanager
    from decimal import Decimal

    from shared import source_introspection as discovery
    from shared.db.models import (
        DataSource,
        Measure,
        Model,
        ModelColumn,
        ModelTable,
        ModelVersion,
        Project,
        ProjectConnection,
    )
    from shared.model_snapshot.serialiser import snapshot_model
    from shared.schema_drift.remediation import enrich_discovered_column_type
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from src.rewrite.source_sql import _build_source_sql
    from src.semantic import snapshot_resolver
    from test_render_golden import _bound

    pg.execute("CREATE TEMP TABLE avg_inputs(value numeric(10,2))")
    pg.execute("INSERT INTO avg_inputs VALUES (1.01),(1.02)")
    pg.execute("SELECT nspname FROM pg_namespace WHERE oid = pg_my_temp_schema()")
    source_schema = pg.fetchone()[0]

    class CatalogueConnection:
        async def fetch(self, sql):
            prefix = "SHOW COLUMNS FROM TABLE "
            assert sql.startswith(prefix)
            relation = sqlglot.to_table(sql.removeprefix(prefix))
            pg.execute(
                "SELECT column_name, data_type, is_nullable, numeric_precision, numeric_scale "
                "FROM information_schema.columns WHERE table_schema = %s AND table_name = %s "
                "ORDER BY ordinal_position",
                (relation.db, relation.name),
            )
            names = [c.name for c in pg.description]
            return [dict(zip(names, r)) for r in pg.fetchall()]

    @asynccontextmanager
    async def acquire(*args, **kwargs):
        yield CatalogueConnection()

    async def endpoint(*args, **kwargs):
        return "owned-disposable-source", 5432, "test"

    monkeypatch.setattr("shared.source_pool.acquire_source_connection", acquire)
    monkeypatch.setattr(discovery, "resolve_source_db_endpoint", endpoint)
    monkeypatch.setattr(discovery, "_introspect_scope", lambda *args: "test-discovery")
    columns = await discovery._DISCOVER_COLUMNS_DISPATCH["redshift"](
        {}, {}, schema=source_schema, table="avg_inputs")
    assert columns[0]["data_type"] == "numeric(10,2)"

    url = os.environ["TESSALLITE_VERSIONING_DB_URL"]
    async with tenant_schema_pool.schema(url) as schema:
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        try:
            async with AsyncSession(engine, expire_on_commit=False) as db:
                project = Project(slug="decimal-discovery", display_name="Discovery AVG")
                db.add(project)
                await db.flush()
                model = Model(project_id=project.id, slug="golden", display_name="Discovery AVG", seed="discovery")
                connection = ProjectConnection(project_id=project.id, display_name="Redshift", connection_type="redshift",
                                               encrypted_credentials=b"unused-test-only")
                db.add_all([model, connection])
                await db.flush()
                source = DataSource(model_id=model.id, project_connection_id=connection.id,
                                    source_type="jdbc", display_name="Discovery source")
                db.add(source)
                await db.flush()
                table = ModelTable(model_id=model.id, source_id=source.id, table_type="fact",
                                   physical_name="avg_inputs", alias="f", display_name="Inputs")
                db.add(table)
                await db.flush()
                column = ModelColumn(model_table_id=table.id, column_name="value", data_type="numeric")
                db.add(column)
                await db.flush()
                measure = Measure(model_id=model.id, name="mean_amount", default_agg="avg", source_column_id=column.id)
                db.add(measure)
                await db.commit()
                model_id, column_id = model.id, column.id
                db.expire_all()
                column = await db.get(ModelColumn, column_id)
                model = await db.get(Model, model_id)
                assert column.data_type == "numeric"
                original = ModelVersion(model_id=model.id, version_number=1,
                                        snapshot_json=await snapshot_model(model.id, db), created_by="regression")
                db.add(original)
                await db.flush()
                model.deployed_version_id = original.id
                model.deploy_epoch = 1
                await db.commit()
                await enrich_discovered_column_type(column, columns[0]["data_type"], db, table=table)
                await db.commit()
                await db.refresh(column)
                assert column.data_type == "numeric(10,2)"
                snapshot_resolver.reset_request_pins()
                old_shape = await snapshot_resolver.resolve_deployed_shape(model, db)
                assert old_shape.columns_by_id[str(column.id)]["data_type"] == "numeric"
                snapshot = await snapshot_model(model.id, db)
                assert snapshot["columns"][0]["data_type"] == "numeric(10,2)"
                version = ModelVersion(model_id=model.id, version_number=2, snapshot_json=snapshot, created_by="regression")
                db.add(version)
                await db.flush()
                model.deployed_version_id = version.id
                model.deploy_epoch = 2
                column.data_type = "text"  # draft edits must not alter the deployment
                await db.commit()
                snapshot_resolver.reset_request_pins()
                shape = await snapshot_resolver.resolve_deployed_shape(model, db)
                assert shape.columns_by_id[str(column.id)]["data_type"] == "numeric(10,2)"
                bound = _bound(measures=shape.measures, raw_query="SELECT mean_amount FROM golden")
                bound.model = model
                bound.logical_query.model_id = model.id
                bound.deployed_shape = shape
                canonical = await _build_source_sql(bound, db, target_dialect="postgres")
                rendered = await _build_source_sql(bound, db, target_dialect="redshift")
                _compare_average_scale_with_postgres(pg, canonical, [(Decimal("1.015"),)], rendered_sql=rendered)
        finally:
            snapshot_resolver.invalidate()
            snapshot_resolver.reset_request_pins()
            await engine.dispose()


def _postgres_with_component_extract(tree):
    """Evaluate Redshift's integer/component extraction contract on PostgreSQL."""
    for node in list(tree.find_all(sqlglot.exp.Extract)):
        part = node.this.name.lower()
        if part in {"s", "sec", "second", "seconds", "secs"}:
            node.replace(sqlglot.exp.Trunc(this=node.copy()))
        elif part.startswith(("micro", "usec")) or part == "us":
            node.set("this", sqlglot.exp.Var(this="MICROSECOND"))
            node.replace(sqlglot.exp.Mod(this=node.copy(), expression=sqlglot.exp.Literal.number(1000)))
        elif part.startswith(("milli", "msec")) or part == "ms":
            node.set("this", sqlglot.exp.Var(this="MILLISECOND"))
            node.replace(sqlglot.exp.Trunc(this=sqlglot.exp.Mod(
                this=node.copy(), expression=sqlglot.exp.Literal.number(1000))))
    return tree


@pytest.mark.parametrize("part,expected", [
    *((p, "3.5") for p in ("SECOND", "seconds", "s", "sec", "secs")),
    *((p, "3500") for p in ("MILLISECOND", "milliseconds", "millisecon", "ms", "msec", "msecond", "mseconds", "msecs")),
    *((p, "3500000") for p in ("MICROSECOND", "microseconds", "microsecon", "us", "usec", "usecond", "useconds", "usecs")),
])
@pytest.mark.parametrize("derived", ["SELECT AVG({value}) FROM {source}",
    "SELECT AVG(q.v) FROM (SELECT {value} AS v FROM {source}) q"])
def test_fractional_timestamp_extraction_average(pg, part, expected, derived):
    from decimal import Decimal

    value = f"EXTRACT({part} FROM d::timestamp)"
    source = "(VALUES ('2024-01-01 00:00:03.189717'),('2024-01-01 00:00:03.810283'),(NULL)) t(d)"
    _compare_average_scale_with_postgres(pg, derived.format(value=value, source=source),
                                         [(Decimal(expected),)], component_extract=True)


@pytest.mark.parametrize("kind,values", [
    ("timestamp", "('2024-01-01 00:00:03.189717'),('2024-01-01 00:00:59.999999'),('2024-01-01 00:01:00.000001'),(NULL)"),
    ("timestamptz", "('2024-01-01 00:00:03.189717+03'),('2024-01-01 00:00:59.999999+03'),('2024-01-01 00:01:00.000001+03'),(NULL)"),
    ("time", "('12:00:03.189717'),('12:00:59.999999'),('12:01:00.000001'),(NULL)"),
    ("timetz", "('12:00:03.189717+03'),('12:00:59.999999-05'),('12:01:00.000001+03'),(NULL)"),
    ("interval", "('1 day 12:00:03.189717'),('12:00:59.999999'),('-12:00:03.123456'),('1 month 0.000001 second'),(NULL)"),
])
@pytest.mark.parametrize("part", ["SECOND", "MILLISECOND", "MICROSECOND"])
def test_temporal_extraction_values_and_averages(pg, kind, values, part):
    sql = f"SELECT EXTRACT({part} FROM d::{kind}) FROM (VALUES {values}) t(d)"
    pg.execute(sql)
    expected = pg.fetchall()
    rendered = sqlglot.parse_one(_redshift(sql), read="redshift")
    # These functions have no TIME/TIMETZ/INTERVAL overload in Redshift.
    if kind in {"time", "timetz", "interval"}:
        assert not list(rendered.find_all(sqlglot.exp.TimestampTrunc, sqlglot.exp.DateDiff))
    pg.execute(_postgres_with_component_extract(rendered).sql("postgres"))
    assert pg.fetchall() == expected
    avg_sql = f"SELECT AVG(EXTRACT({part} FROM d::{kind})) FROM (VALUES {values}) t(d)"
    _compare_average_scale_with_postgres(pg, avg_sql, component_extract=True)


@pytest.mark.parametrize("seconds,expected", [
    ("10.250000", 21), ("10.500000", 22), ("10.750000", 22), ("10.999999", 22), ("11.000000", 23), (None, None),
])
def test_bucket_of_fractional_seconds_matches_on_every_redshift_renderer(pg, seconds, expected):
    """Bug-18174, Bug-14718: the calculated attribute preview, governed serving and
    both materialisation renderers bucket PostgreSQL's fractional seconds, not
    Redshift's whole-second EXTRACT. Each rendered statement runs on PostgreSQL
    with EXTRACT narrowed to Redshift's component values."""
    import asyncio
    import types
    from unittest.mock import patch

    from shared.semantic.materialization_plan import MaterializationPlan, render_materialization_plan
    from shared.semantic.uda_validation import probe_uda_expression

    bucket = "WIDTH_BUCKET(CAST(EXTRACT(SECOND FROM event_time) AS NUMERIC(10,6)), 0, 60, 120)"
    query = f"SELECT {bucket} AS bucket FROM events"
    pg.execute("CREATE TEMPORARY TABLE events (event_time timestamp)")
    pg.execute("INSERT INTO events VALUES (%s)", (None if seconds is None else f"2026-01-01 12:00:{seconds}",))
    pg.execute(query)
    assert pg.fetchall() == [(expected,)]

    def run(redshift_sql: str) -> list[tuple]:
        tree = sqlglot.parse_one(redshift_sql, read="redshift")
        assert tree.find(sqlglot.exp.WidthBucket) is None
        pg.execute(_postgres_with_component_extract(tree).sql("postgres"))
        return pg.fetchall()

    async def execute(connection, sql, **kwargs):
        (value,), = run(sql)
        return [{"__uda_probe": value}], ["__uda_probe"]

    with patch("shared.source_executor.execute_source_sql", execute):
        preview = asyncio.run(probe_uda_expression(
            None, physical_name="events", connection=types.SimpleNamespace(connection_type="redshift"),
            expression=bucket,
            referenced_column_types={"event_time": "timestamp"}, tenant_slug="demo", sample=True,
        ))
    assert preview.success, preview.error
    assert preview.sample_value == (None if expected is None else str(expected))

    assert run(_redshift(query)) == [(expected,)]
    schema = {"events": {"event_time": "timestamp"}}
    same_source = render_materialization_plan(
        MaterializationPlan(drop_sql=None, create_sql=f"CREATE TABLE rollup AS {query}"),
        target_connector="redshift", source_schema=schema,
    )
    create = sqlglot.parse_one(same_source.statements[0], read="redshift")
    assert run(create.expression.sql(dialect="redshift")) == [(expected,)]
    cross_source = render_materialization_plan(
        MaterializationPlan(drop_sql=None, create_sql="CREATE TABLE rollup (bucket int)", select_sql=query),
        target_connector="postgresql", source_connector="redshift", source_schema=schema,
    )
    assert run(cross_source.select_sql) == [(expected,)]



def test_conditional_full_width_decimal_cannot_borrow_average_range(pg):
    sql = ("SELECT AVG(CASE WHEN q.y=1 THEN q.a ELSE "
           "1.0000000000000000001::numeric(38,19) END) "
           "FROM (SELECT y, AVG(x::int) AS a FROM "
           "(VALUES (1,1),(1,1),(1,2)) t(x,y) GROUP BY y) q")
    pg.execute(sql)
    assert pg.fetchone()[0] is not None
    with pytest.raises(SemanticBindingError, match="38 decimal digits"):
        _redshift(sql)
    # A bounded branch with more decimals than the average still fits its range.
    _compare_average_scale_with_postgres(pg, sql.replace("numeric(38,19)", "numeric(30,20)").replace(
        "1.0000000000000000001", "3"), [(2,)])


def test_filtered_discrete_percentile_float_boundary(pg):
    values = ",".join(f"({i})" for i in range(1, 26))
    query = (
        "SELECT PERCENTILE_DISC(0.28) WITHIN GROUP (ORDER BY x) "
        "FILTER (WHERE x > 0) AS pct "
        f"FROM (VALUES {values}) AS sales(x)"
    )
    assert _compare_with_postgres(pg, query) == [(8,)]


@pytest.mark.parametrize("aggregate", ["MODE()", "PERCENTILE_CONT(0.5)", "PERCENTILE_DISC(0.75)"])
@pytest.mark.parametrize("direction", ["ASC", "DESC"])
def test_filtered_ordered_groups_keep_empty_groups_and_sibling_measures(pg, aggregate, direction):
    group_key = "1" if direction == "DESC" else "g"
    query = (
        f"SELECT g AS g, {aggregate} WITHIN GROUP (ORDER BY t.x {direction}) FILTER (WHERE t.keep), COUNT(*) "
        "FROM (VALUES (1,1,true),(1,4,true),(1,4,true),(1,8,true),(1,8,true),"
        "(1,99,false),(1,99,false),(1,99,false),(1,NULL,true),(2,3,false),(3,5,true)) t(g,x,keep) "
        f"WHERE t.g < 3 GROUP BY {group_key} ORDER BY g"
    )
    rendered = _redshift(query).upper()
    assert "FILTER" not in rendered and "MODE(" not in rendered and "PERCENTILE_DISC(" not in rendered
    _compare_with_postgres(pg, query)

    if aggregate == "PERCENTILE_CONT(0.5)":
        return
    _install_byte_conversion(pg)
    # A discrete percentile selects by position, so text needs a code point collation.
    collation = "" if aggregate == "MODE()" else " COLLATE pg_catalog.ucs_basic"
    aggregate = "MODE()" if aggregate == "MODE()" else "PERCENTILE_DISC(0.4)"
    text_query = (
        f"SELECT g AS region, {aggregate} WITHIN GROUP (ORDER BY t.x{collation} {direction}) "
        "FILTER (WHERE t.keep), COUNT(*) FROM (VALUES "
        "(1,'A ',true),(1,'A',true),(1,'A ',true),(1,'A',true),"
        "(1,'B',true),(1,'B',true),(1,'B',true),(1,NULL,true),(2,'C',false)) t(g,x,keep) "
        "GROUP BY region ORDER BY region"
    )
    rendered = _redshift(text_query)
    windows = list(sqlglot.parse_one(rendered, read="redshift").find_all(sqlglot.exp.Window))
    for window in windows:
        if isinstance(window.this, sqlglot.exp.Count):
            if aggregate != "MODE()":
                continue
            keys = window.args["partition_by"]
        else:
            keys = window.args["order"].expressions
        assert "TO_VARBYTE" in keys[-1].sql("redshift").upper()
    actual = _compare_with_postgres(pg, text_query)
    assert pg.description[0].name == "region"
    expected = "B" if aggregate == "MODE()" or direction == "DESC" else "A "
    assert actual == [(1, expected, 8), (2, None, 1)]

    # Text groups that differ only by trailing blanks stay apart in every
    # layer, since Redshift compares such text as equal.
    group_query = (
        f"SELECT t.region, {aggregate} WITHIN GROUP (ORDER BY t.amount {direction}) "
        "FILTER (WHERE t.keep), COUNT(*) FROM (VALUES ('North',10,true),('North ',20,true),"
        "('North ',20,true),('South',5,false)) t(region,amount,keep) GROUP BY t.region ORDER BY t.region"
    )
    tree = sqlglot.parse_one(_redshift(group_query), read="redshift")
    partitions = [w.args["partition_by"] for w in tree.find_all(sqlglot.exp.Window)]
    assert partitions and all("TO_VARBYTE" in p[0].sql("redshift").upper() for p in partitions)
    assert any("TO_VARBYTE" in key.sql("redshift").upper() for key in tree.args["group"].expressions)
    assert _compare_with_postgres(pg, group_query) == [("North", 10, 1), ("North ", 20, 2), ("South", None, 1)]


@pytest.mark.parametrize("projection,source", [
    ("g AS region, h AS region", "(VALUES (1,2,10)) t(g,h,x)"),
    # The star hides whether "region" is an input column.
    ("g AS region", "(SELECT * FROM undescribed) q"),
    ("g AS region", "(SELECT * FROM undescribed) q(g)"),
    ("CAST(g AS INTEGER) AS region", "(SELECT * FROM (SELECT * FROM undescribed) u(g)) q"),
    ("g AS region", "undescribed AS q(g)"),
])
def test_filtered_rank_group_refuses_unresolved_output_aliases(projection, source):
    with pytest.raises(SemanticBindingError, match="ambiguous|Cannot resolve"):
        _redshift(f"SELECT {projection}, MODE() WITHIN GROUP (ORDER BY CAST(x AS INTEGER)) "
                  f"FILTER (WHERE x > 0) FROM {source} GROUP BY region")


_ROWS = "(VALUES (1,2,10),(1,3,20),(1,3,20)) AS t(g,region,x)"


@pytest.mark.parametrize("prefix,source", [
    ("", _ROWS),
    ("WITH q(g) AS (SELECT a, region, x FROM sales) ", "q"),
    ("", "(SELECT a, region, x FROM sales) q(g)"),
    ("", "sales AS q(g)"),
    (f"WITH q AS (SELECT * FROM {_ROWS}) ", "q"),
    ("", f"(SELECT * FROM (SELECT * FROM {_ROWS}) a) q"),
])
@pytest.mark.parametrize("aggregate", ["MODE()", "PERCENTILE_DISC(0.5)"])
def test_filtered_rank_group_prefers_input_over_output(pg, prefix, source, aggregate):
    schema = None
    if "sales" in prefix + source:
        pg.execute(f"CREATE TEMP TABLE sales AS SELECT g AS a, region, x FROM {_ROWS}")
        schema = MappingSchema({"sales": {"a": "int", "region": "int", "x": "int"}}, dialect="postgres")
    actual = _compare_with_postgres(pg, (
        f"{prefix}SELECT g AS region, {aggregate} WITHIN GROUP (ORDER BY CAST(x AS INTEGER)) "
        f"FILTER (WHERE x > 0) AS most, COUNT(*) AS n FROM {source} GROUP BY g, region ORDER BY 2"
    ), schema=schema)
    assert actual == [(1, 10, 1), (1, 20, 2)]


@pytest.mark.parametrize("aggregate", ["MODE()", "PERCENTILE_DISC(0.5)"])
def test_filtered_rank_resolves_grouping_fields(pg, aggregate):
    pg.execute("CREATE TEMP TABLE sales AS SELECT * FROM (VALUES (1,10),(2,20)) t(g,x)")
    schema = MappingSchema({"sales": {"g": "int", "x": "int"}}, dialect="postgres")
    measure = f"{aggregate} WITHIN GROUP (ORDER BY x) FILTER (WHERE x>0)"
    for projection, key, source in (
        ("t.g", "g", "sales t"), ("g", "t.g", "sales t"),
        ("t.g", "g", "(SELECT * FROM (VALUES (1,10),(2,20)) q(g,x)) t"),
        ("t.g + 1", "g + 1", "sales t"),
    ):
        sql = (f"SELECT {projection}, {measure} FROM {source} GROUP BY {key} "
               f"HAVING {key} > 0 ORDER BY {projection}")
        assert _compare_with_postgres(pg, sql, schema=schema) == (
            [(2, 10), (3, 20)] if "+" in key else [(1, 10), (2, 20)]
        )
    with pytest.raises(SemanticBindingError, match="Cannot (resolve|preserve)"):
        _redshift(f"SELECT g, {measure} FROM sales t CROSS JOIN (VALUES (3)) u(g) GROUP BY g", schema)
    joined = (f"SELECT t.g, u.g, {measure} FROM sales t CROSS JOIN (VALUES (3),(4)) u(g) "
              "GROUP BY t.g, u.g ORDER BY 1,2")
    assert _compare_with_postgres(pg, joined, schema=schema) == [
        (1, 3, 10), (1, 4, 10), (2, 3, 20), (2, 4, 20),
    ]


@pytest.mark.parametrize("aggregate", ["MODE()", "PERCENTILE_DISC(0.5)"])
@pytest.mark.parametrize("projection,key,having,populated", [
    ("2 AS bucket", "bucket", "", [(2, 20)]),
    ("2 AS bucket", "1", "", [(2, 20)]),
    ("2 AS bucket, g", "bucket, g", "", [(2, 1, 20)]),
    ("g, 2 AS bucket", "2, g", "", [(1, 2, 20)]),
    ("2 AS bucket", "bucket", " HAVING COUNT(*) > 5", []),
])
def test_filtered_rank_constant_group_keys_keep_value_and_cardinality(pg, aggregate, projection, key, having, populated):
    """A grouping alias or position resolving to a constant groups every row
    once and is never read as a projection position (Bug-14600, Bug-19421)."""
    from shared.semantic.materialization_plan import translate_canonical

    pg.execute("CREATE TEMP TABLE sales(g int, x int, keep boolean)")
    columns = {"g": "int", "x": "int", "keep": "boolean"}
    schema = MappingSchema({"sales": columns}, dialect="postgres")
    query = (f"SELECT {projection}, {aggregate} WITHIN GROUP (ORDER BY x) FILTER (WHERE keep) AS m "
             f"FROM sales GROUP BY {key}{having} ORDER BY 1")
    built = translate_canonical(query, "redshift", source_schema={"sales": columns})
    rejected = [row[:-1] + (None,) for row in populated]
    for rows, expected in (("(1,10,true),(1,20,true),(1,20,true)", populated), ("", []), ("(1,10,false)", rejected)):
        pg.execute("TRUNCATE sales")
        if rows:
            pg.execute(f"INSERT INTO sales VALUES {rows}")
        assert _compare_with_postgres(pg, query, schema=schema) == expected
        pg.execute(built)
        assert pg.fetchall() == expected


@pytest.mark.parametrize("aggregate", ["MODE()", "PERCENTILE_DISC(0.5)"])
@pytest.mark.parametrize("key", ["1", "bucket", "CASE WHEN RANDOM() < 0.5 THEN 0 ELSE 1 END"])
def test_filtered_rank_refuses_volatile_groups(aggregate, key):
    projection = "CASE WHEN RANDOM() < 0.5 THEN 0 ELSE 1 END AS bucket, " if key in ("1", "bucket") else ""
    with pytest.raises(SemanticBindingError, match="repeatable grouping"):
        _redshift(f"SELECT {projection}{aggregate} WITHIN GROUP (ORDER BY x) FILTER (WHERE x>0), "
                  f"COUNT(*) FROM (VALUES (10),(20)) t(x) GROUP BY {key}")


def test_bigquery_filtered_distinct_string_order(pg):
    from shared.semantic.materialization_plan import translate_canonical

    pg.execute("CREATE TEMP TABLE sales AS SELECT * FROM (VALUES "
               "('B',true),('A',true),('A',true),('C',false),(NULL,true)) t(x,keep)")
    sql = ("SELECT STRING_AGG(DISTINCT x, ',' ORDER BY x ASC NULLS FIRST) FILTER (WHERE keep), "
           "STRING_AGG(DISTINCT x, ',' ORDER BY x ASC NULLS FIRST) FILTER (WHERE FALSE) FROM sales")
    pg.execute(sql)
    expected = pg.fetchone()
    assert expected == ("A,B", None)
    tree = sqlglot.parse_one(sql, read="postgres")
    for rendered in (render_tree_for_dialect(tree, "bigquery"), translate_canonical(sql, "bigquery")):
        pg.execute(sqlglot.transpile(rendered, read="bigquery", write="postgres")[0])
        assert pg.fetchone() == expected
    for dialect in ("tsql", "redshift", "snowflake"):
        with pytest.raises(SemanticBindingError, match="DISTINCT ordering"):
            render_tree_for_dialect(tree, dialect)


def _as_snowflake_on_postgres(rendered: str) -> str:
    """Snowflake SQL for PostgreSQL, keeping LISTAGG's documented result: an
    empty string when no input value is non-NULL."""
    tree = sqlglot.parse_one(rendered, read="snowflake")
    for node in list(tree.find_all(sqlglot.exp.GroupConcat)):
        outer = node.parent if isinstance(node.parent, sqlglot.exp.Window) else node
        outer.replace(sqlglot.exp.Coalesce(this=outer.copy(), expressions=[sqlglot.exp.Literal.string("")]))
    return tree.sql("postgres")


@pytest.mark.parametrize("order", ["", " ORDER BY x"])
@pytest.mark.parametrize("rows,labels", [
    ("", None),
    ("(1,'A',false),(2,'B',false)", None),
    ("(1,NULL,true),(2,'B',false)", None),
    ("(1,'',true)", ""),
    ("(2,'B',true),(1,'A',true),(3,NULL,true),(4,'C',false)", "A,B"),
])
def test_snowflake_string_aggregate_is_null_without_a_qualifying_value(pg, order, rows, labels):
    """Filtered, explicitly conditioned and windowed STRING_AGG on Snowflake
    return NULL, not LISTAGG's empty string, when no value qualifies
    (Bug-13787, Bug-19420)."""
    from shared.semantic.materialization_plan import translate_canonical

    pg.execute("CREATE TEMP TABLE sales(x int, label text, keep boolean)")
    if rows:
        pg.execute(f"INSERT INTO sales VALUES {rows}")
    aggregate = f"STRING_AGG(label, ','{order}) FILTER (WHERE keep)"
    queries = (
        f"SELECT {aggregate} AS labels, CASE WHEN {aggregate} IS NULL THEN 0 ELSE 1 END AS has_label, "
        f"STRING_AGG(CASE WHEN keep THEN label END, ','{order}) AS conditioned FROM sales",
        "SELECT x, STRING_AGG(label, ',') FILTER (WHERE keep) OVER (PARTITION BY x % 2) FROM sales ORDER BY x",
    )
    for query in queries:
        pg.execute(query)
        expected = pg.fetchall()
        tree = sqlglot.parse_one(query, read="postgres")
        for rendered in (render_tree_for_dialect(tree, "snowflake"), translate_canonical(query, "snowflake")):
            pg.execute(_as_snowflake_on_postgres(rendered))
            assert pg.fetchall() == expected
    pg.execute(queries[0])
    [(returned, has_label, conditioned)] = pg.fetchall()
    assert has_label == int(labels is not None)
    assert returned == conditioned and (returned == labels or not order)
    with pytest.raises(SemanticBindingError, match="evaluated twice"):
        render_tree_for_dialect(sqlglot.parse_one(
            "SELECT STRING_AGG(CASE WHEN RANDOM() < 0.5 THEN label END, ',') FROM sales", read="postgres",
        ), "snowflake")


@pytest.mark.parametrize("aggregate,value", [
    ("MODE()", "unknown_value"),
    ("MODE()", "x::char(4)"),
    ("MODE()", 'x COLLATE "custom"'),
    # Position in text depends on the collation; only code point order is proven.
    ("PERCENTILE_DISC(0.5)", "x::text"),
    ("PERCENTILE_DISC(0.5)", 'x::text COLLATE "de_DE"'),
])
def test_filtered_rank_refuses_unproven_order(aggregate, value):
    with pytest.raises(SemanticBindingError, match="filtered aggregate ordering"):
        _redshift(f"SELECT {aggregate} WITHIN GROUP (ORDER BY {value}) FILTER (WHERE keep) FROM t")



@pytest.mark.parametrize("calculation,expected", [
    ("d + INTERVAL '1.5 month'", [("MONTH", 1), ("DAY", 15)]),
    ("INTERVAL '-1.25 months' + d", [("MONTH", -1), ("DAY", -7), ("SECOND", -43200)]),
    ("d - INTERVAL '0.01 month'", [("SECOND", -25920)]),
    ("d + INTERVAL '0.5 year'", [("MONTH", 6)]),
    ("d + (INTERVAL '1.5 months' + INTERVAL '2 days')", [("MONTH", 1), ("DAY", 17)]),
    ("(INTERVAL '1.5 months' + INTERVAL '2 days') + d", [("MONTH", 1), ("DAY", 17)]),
    ("d + (INTERVAL '1.5 months' - INTERVAL '2 days')", [("MONTH", 1), ("DAY", 13)]),
    ("d - (INTERVAL '1.5 months' + INTERVAL '2 days')", [("MONTH", -1), ("DAY", -17)]),
    ("d + INTERVAL '1.5 months 2 days'", [("MONTH", 1), ("DAY", 17)]),
    ("d + INTERVAL '1 mon 2.5 days 01:30:00'", [("MONTH", 1), ("DAY", 2), ("SECOND", 48600)]),
    # Two temporal operations clamp at each month end, unlike one combined interval.
    ("(d + INTERVAL '1 month') + INTERVAL '1 month'", [("MONTH", 1), ("MONTH", 1)]),
])
def test_calendar_steps_are_integral_and_applied_in_order(pg, calculation, expected):
    """Every DATEADD step has a whole count and operates on the date, never on
    an interval, and the steps give PostgreSQL's dates (Bug-14800, Bug-19422)."""
    from shared.semantic.materialization_plan import translate_canonical

    query = f"SELECT {calculation} FROM t"
    for rendered in (_redshift(query), translate_canonical(query, "redshift")):
        nodes = list(sqlglot.parse_one(rendered, read="redshift").find_all(sqlglot.exp.TsOrDsAdd))
        steps = [(step.args["unit"].name.upper(), int(step.expression.sql())) for step in nodes]
        assert steps[::-1] == expected
        assert isinstance(nodes[-1].this, sqlglot.exp.Column) and nodes[-1].this.name == "d"
    applied = "d"
    for unit, count in expected:
        applied = f"({applied} + INTERVAL '{count} {unit}')"
    pg.execute(f"SELECT ({calculation})::timestamp, {applied}::timestamp FROM (VALUES "
               "(DATE '2024-01-31'), (DATE '2023-01-31'), (DATE '2024-02-29'), (DATE '2024-12-31')) t(d)")
    assert all(canonical == stepped for canonical, stepped in pg.fetchall())


@pytest.mark.parametrize("calculation", ["d + INTERVAL '1 month' * 2", "d + INTERVAL '1 month 3 fortnights'"])
def test_calendar_interval_beyond_literal_terms_is_refused(calculation):
    with pytest.raises(SemanticBindingError, match="calendar interval|Combine calendar"):
        _redshift(f"SELECT {calculation} FROM t")
