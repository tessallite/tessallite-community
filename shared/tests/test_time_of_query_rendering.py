"""PostgreSQL's time-of-query functions reach each source in a form it reads.

A query written for Tessallite is PostgreSQL. ``CURRENT_DATE``,
``CURRENT_TIME``, ``CURRENT_TIMESTAMP``, ``LOCALTIME``, ``LOCALTIMESTAMP``,
``now()`` and ``transaction_timestamp()`` are translated for the model's source
by sqlglot with the project's corrections (``shared.sqlglot_time_of_query``).
The expected text per source is that source's documented spelling of the same
value. The PostgreSQL text is also run on a real PostgreSQL when
``TESSALLITE_ROUND_TRIP_TEST_DB_URL`` names one.
"""
from __future__ import annotations

import datetime as dt

import pytest
import sqlglot

import shared.sqlglot_compat  # noqa: F401  (registers the corrections)
from shared.sqlglot_time_of_query import has_time_of_query
from shared.tests.real_pg import require_real_pg_urls

# function -> the text each source is sent.
_RENDERED = {
    "CURRENT_DATE": {
        "postgres": "CURRENT_DATE", "redshift": "CURRENT_DATE", "bigquery": "CURRENT_DATE",
        "snowflake": "CURRENT_DATE", "spark": "CURRENT_DATE", "tsql": "CAST(GETDATE() AS DATE)",
    },
    "CURRENT_TIME": {
        "postgres": "CURRENT_TIME", "redshift": "CAST(CAST(GETDATE() AS TIME) AS TIME WITH TIME ZONE)", "bigquery": "CURRENT_TIME()",
        "snowflake": "CURRENT_TIME()", "tsql": "CAST(GETDATE() AS TIME)",
    },
    "CURRENT_TIMESTAMP": {
        "postgres": "CURRENT_TIMESTAMP", "redshift": "GETDATE()", "bigquery": "CURRENT_TIMESTAMP()",
        "snowflake": "CURRENT_TIMESTAMP()", "spark": "CURRENT_TIMESTAMP()", "tsql": "GETDATE()",
    },
    "LOCALTIME": {
        "postgres": "LOCALTIME", "redshift": "CAST(GETDATE() AS TIME)", "bigquery": "CURRENT_TIME()",
        "snowflake": "CURRENT_TIME", "tsql": "CAST(GETDATE() AS TIME)",
    },
    "LOCALTIMESTAMP": {
        "postgres": "LOCALTIMESTAMP", "redshift": "CAST(GETDATE() AS TIMESTAMP)", "bigquery": "CURRENT_DATETIME()",
        "snowflake": "CURRENT_TIMESTAMP", "spark": "LOCALTIMESTAMP()", "tsql": "GETDATE()",
    },
}
# The two other spellings of CURRENT_TIMESTAMP.
_RENDERED["now()"] = _RENDERED["CURRENT_TIMESTAMP"]
_RENDERED["transaction_timestamp()"] = _RENDERED["CURRENT_TIMESTAMP"]

_CASES = [
    (function, dialect, text)
    for function, by_dialect in _RENDERED.items()
    for dialect, text in by_dialect.items()
]


def _render(function: str, dialect: str) -> str:
    return sqlglot.parse_one(f"SELECT {function}", read="postgres").sql(dialect=dialect)


@pytest.mark.parametrize("function, dialect, text", _CASES)
def test_a_time_of_query_function_is_sent_in_the_source_s_own_form(function, dialect, text):
    assert _render(function, dialect) == f"SELECT {text}"


@pytest.mark.parametrize("function", ["CURRENT_TIME(3)", "LOCALTIME(2)", "LOCALTIMESTAMP(2)"])
def test_a_precision_is_kept_for_postgresql(function):
    assert _render(function, "postgres") == f"SELECT {function}"


@pytest.mark.parametrize("dialect, expression", [
    ("bigquery", "CURRENT_DATETIME('UTC')"),
    ("tsql", "GETUTCDATE()"),
    ("tsql", "SYSUTCDATETIME()"),
])
def test_clock_functions_in_client_dialects_require_fresh_results(dialect, expression):
    sql = f"SELECT {expression}"
    tree = sqlglot.parse_one(sql, read=dialect)
    assert has_time_of_query(tree, sql=sql, dialect=dialect)


_MONTHS = ("(SELECT DATE_TRUNC('month', d) AS m, SUM(v) AS c FROM t "
           "WHERE d BETWEEN '2025-01-01' AND '2025-12-31' GROUP BY DATE_TRUNC('month', d)) AS z")


@pytest.mark.parametrize("sql", [
    f"SELECT m, c FROM {_MONTHS} ORDER BY 1",
    f"SELECT * FROM {_MONTHS} ORDER BY 1",
    f"SELECT z.* FROM {_MONTHS} ORDER BY 2 DESC, 1",
    f"(SELECT * FROM {_MONTHS}) ORDER BY 1",
    f"SELECT DISTINCT ON (1) * FROM {_MONTHS} ORDER BY 1",
    f"SELECT *, COUNT(*) FROM {_MONTHS} GROUP BY 1, 2 ORDER BY 3",
    f"SELECT * FROM (SELECT * FROM {_MONTHS} ORDER BY 1 LIMIT 3) AS y ORDER BY 2",
])
def test_a_column_position_beside_a_star_does_not_stop_the_time_check(sql):
    """Bug-19628: a position names an output column. It has no type to find,
    so the check answers as it does for columns written by name."""
    tree = sqlglot.parse_one(sql, read="postgres")
    sent = tree.sql("postgres")
    for schema, expected in (({"t": {"d": "date", "v": "numeric"}}, False), ({"t": {"d": "timetz", "v": "numeric"}}, True)):
        assert has_time_of_query(tree, sql=sql, check_routines=False, schema=schema) is expected
    assert tree.sql("postgres") == sent


@pytest.mark.parametrize("dialect", ["bigquery", "snowflake", "spark", "tsql"])
def test_a_column_position_beside_a_star_is_sent_to_every_source(dialect):
    """Bug-19628: the source receives the star and the position unchanged, and
    the inner query exactly as it is when the columns are written by name."""
    from shared.sqlglot_postgres_functions import rewrite_postgres_functions

    inner = "(SELECT g, SUM(n) - 1 AS c, CONCAT(g, n) AS k FROM t GROUP BY g, n) AS z ORDER BY 1"
    star, named = (
        rewrite_postgres_functions(
            sqlglot.parse_one(f"SELECT {columns} FROM {inner}", read="postgres"), dialect,
            schema={"t": {"g": "text", "n": "integer"}},
        ).sql(dialect)
        for columns in ("*", "z.g, z.c, z.k")
    )
    assert star == named.replace("z.g, z.c, z.k", "*", 1)
    assert "ORDER BY 1" in star


@pytest.mark.asyncio
async def test_postgresql_runs_each_function_as_it_is_sent():
    """Each rendered text runs, gives a value of its own type, and names the
    moment the transaction started."""
    import asyncpg
    from sqlalchemy.engine import make_url

    (dsn,) = require_real_pg_urls("TESSALLITE_ROUND_TRIP_TEST_DB_URL")
    url = make_url(dsn)
    conn = await asyncpg.connect(
        host=url.host or "127.0.0.1", port=url.port or 5432, database=url.database,
        user=url.username, password=url.password,
    )
    wanted = {
        "CURRENT_DATE": (dt.date, "CAST(CURRENT_TIMESTAMP AS DATE)"),
        "CURRENT_TIME": (dt.time, "CAST(CURRENT_TIMESTAMP AS TIMETZ)"),
        "CURRENT_TIMESTAMP": (dt.datetime, "CURRENT_TIMESTAMP"),
        "LOCALTIME": (dt.time, "CAST(CURRENT_TIMESTAMP AS TIME)"),
        "LOCALTIMESTAMP": (dt.datetime, "CAST(CURRENT_TIMESTAMP AS TIMESTAMP)"),
        "now()": (dt.datetime, "CURRENT_TIMESTAMP"),
        "transaction_timestamp()": (dt.datetime, "CURRENT_TIMESTAMP"),
    }
    try:
        async with conn.transaction():
            for function, (kind, same_moment) in wanted.items():
                sent = _render(function, "postgres")
                value = await conn.fetchval(sent)
                assert type(value) is kind, (function, sent, value)
                assert value == await conn.fetchval(f"SELECT {same_moment}"), (function, sent)
    finally:
        await conn.close()
