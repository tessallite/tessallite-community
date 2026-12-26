import pytest
import sqlglot

from shared.semantic.standard_sql_functions import nonstandard_functions


@pytest.mark.parametrize("sql,expected", [
    ("SELECT pg_sleep(1) FROM m", ("pg_sleep",)),
    ("SELECT set_config('a', 'b', false), nextval('s') FROM m", ("nextval", "set_config")),
    ("SELECT query_to_xml('select * from secret', true, true, '') FROM m", ("query_to_xml",)),
    ("WITH t AS (SELECT dblink('c', 'select 1') FROM m) SELECT * FROM t", ("dblink",)),
    ("SELECT * FROM read_csv('/etc/passwd')", ("readcsv",)),
])
def test_a_source_specific_function_is_named(sql, expected):
    assert nonstandard_functions(sqlglot.parse_one(sql, read="postgres")) == expected


@pytest.mark.parametrize("sql", [
    "SELECT region, SUM(amount) FROM m GROUP BY region",
    "SELECT UPPER(region), DATE_TRUNC('month', d), TO_CHAR(d, 'YYYY') FROM m",
    "SELECT gamma(6), erf(1), random_normal(0, 1), SQRT(amount) FROM m",
    "SELECT age(d), make_date(2026, 1, 1) FROM m",
    "SELECT statement_timestamp(), clock_timestamp(), now(), transaction_timestamp(), timeofday() FROM m",
    "SELECT CARDINALITY(ARRAY[a, b]) FROM m WHERE a = ANY (ARRAY[1, 2]) AND a >= ALL (ARRAY[0, b]) AND b = SOME (ARRAY[3])",
    "SELECT region, RANK() OVER (ORDER BY SUM(amount)) FROM m GROUP BY region",
])
def test_standard_sql_and_the_approved_vocabulary_are_not_named(sql):
    assert nonstandard_functions(sqlglot.parse_one(sql, read="postgres")) == ()
