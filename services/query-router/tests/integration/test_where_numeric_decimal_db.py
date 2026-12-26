"""F2/F4: raw and extracted predicates select exact native NUMERIC members."""
from __future__ import annotations

import os
from decimal import Decimal, localcontext

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from src.parsing.sql_parser import NumericLiteral
from src.rewrite.conditions import _render_condition
from test_where_numeric_literal import _build

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
pytestmark = [pytest.mark.integration, pytest.mark.skipif(not _DB_URL, reason="PostgreSQL URL required")]


@pytest.mark.parametrize("col_type,token", [
    ("NUMERIC", "9007199254740993.5"),
    ("NUMERIC", "-9007199254740993.5"),
    ("BIGNUMERIC", "9007199254740993.5"),
    ("BIGDECIMAL", "0.12345678901234567890123456789012345678"),
])
@pytest.mark.parametrize("path", ["raw_sql", "raw_member", "extracted_sql", "extracted_member"])
@pytest.mark.parametrize("shape", ["eq", "in", "between", "or"])
async def test_f2_f4_native_decimal_rows_match_exact_member(col_type, token, path, shape):
    quoted = path.endswith("member")
    literal = f"'{token}'" if quoted else token
    predicate = {
        "eq": f'"n" = {literal}', "in": f'"n" IN ({literal})',
        "between": f'"n" BETWEEN {literal} AND {literal}',
        "or": f'"n" = {literal} OR "n" = -1',
    }[shape]
    if path.startswith("raw"):
        canonical = _build(
            f"SELECT x FROM t WHERE {predicate}", dims=["n"],
            phys={"n": '"dt"."n"'}, ctypes={"n": col_type},
        ).split(" WHERE ", 1)[1]
    else:
        value = token if quoted else NumericLiteral(float(token), token)
        members = [value, value] if shape == "between" else [value] if shape == "in" else value
        canonical = _render_condition('"dt"."n"', "eq" if shape == "or" else shape, members, col_type=col_type)
        if shape == "or":
            canonical += ' OR "dt"."n" = -1'
    # PostgreSQL executes the canonical predicate against its native NUMERIC
    # data. BigQuery rendering is covered by the companion unit matrix and
    # the independent native BigQuery probe, without pretending BIGDECIMAL is
    # a PostgreSQL type.
    native = "SELECT n FROM t dt WHERE " + canonical
    conn = await asyncpg.connect(make_url(_DB_URL).set(drivername="postgresql").render_as_string(hide_password=False))
    try:
        await conn.execute("CREATE TEMP TABLE t (n NUMERIC)")
        with localcontext() as context:
            context.prec = 80
            value = Decimal(token)
            delta = Decimal(1).scaleb(value.as_tuple().exponent)
            neighbours = [value - delta, value, value + delta]
        await conn.executemany("INSERT INTO t VALUES ($1)", [(value,) for value in neighbours])
        assert [row[0] for row in await conn.fetch(native)] == [Decimal(token)]
    finally:
        await conn.close()
