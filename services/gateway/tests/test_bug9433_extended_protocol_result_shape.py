"""Bug-9433 / Bug-6776 — the described result shape must be the served one.

What was wrong
--------------
``_describe_columns_metadata_only`` answered ``NoData`` for any projection that
was not a bare (or bare-aliased) column. ``NoData`` means "this statement
returns no rows at all", so a client that treats the STATEMENT description as
authoritative — asyncpg, psycopg3, any prepared-statement BI driver — recorded
zero result columns and then failed. An aggregate could not be served over the
extended protocol at all, and neither could ``SELECT *``.

Bug-6776 filed the companion hazard as theoretical ("if derived typing ever
diverges from executed typing, the client decodes rows with a stale
descriptor"). It is not theoretical: ``proto.data_row`` encodes with the
EXECUTED type OID while the client decodes with the DESCRIBED one, so a
divergence hands back corrupted values rather than an error. Both are closed by
deriving the described shape and the served shape from ONE function
(``_projected_result_shape``) and failing closed when they cannot agree.

Why the tests use a real asyncpg client
---------------------------------------
The defect is invisible to a byte-level unit test that only inspects what the
gateway emits: the gateway ALSO sends a correct RowDescription at Execute, so
the bytes look fine. Only a client that fixes its decoders from the statement
description shows the failure. ``asyncpg`` is already a declared gateway
dependency (pyproject.toml), so this needs no new tech — it is the reference
PostgreSQL client, used here as the oracle. Startup/auth is performed by the
harness (real auth needs a live model-service); everything from the first
frontend message onward is the real production ``_query_loop``.

Execution scope: isolated (ephemeral loopback port, no DB, no live services).
Gate tier: T1 (producer/consumer contract — the PG wire protocol itself).
"""
from __future__ import annotations

import asyncio
import decimal
import struct
from datetime import datetime, timezone

import asyncpg
import pytest

import src.jdbc.server as jdbc_server
from src.jdbc import protocol as proto
from src.jdbc.server import PGWireServer

_TABLE_COLUMNS = {
    "modely": [
        {"name": "account_type", "data_type": "text"},
        {"name": "amount", "data_type": "numeric"},
        {"name": "txns", "data_type": "integer"},
    ]
}


async def _harness_startup(reader, writer) -> None:
    """Answer SSLRequest + StartupMessage, then hand over to the real loop."""
    while True:
        header = await reader.readexactly(4)
        length = struct.unpack("!I", header)[0]
        body = await reader.readexactly(length - 4)
        if struct.unpack("!I", body[:4])[0] == 80877103:  # SSLRequest
            writer.write(b"N")
            await writer.drain()
            continue
        break
    writer.write(proto.startup_sequence(pid=4242, secret=1))
    await writer.drain()


def _make_handler():
    server = PGWireServer()
    server._model_names = ["modely"]
    server._table_columns = {k: list(v) for k, v in _TABLE_COLUMNS.items()}
    server._table_model_id = {"modely": "m-1"}
    server._table_persona_id = {"modely": None}
    server._table_include_hidden = {"modely": False}
    server._table_query_name = {"modely": "modely"}
    server._model_id = "m-1"
    server._jwt_token = "jwt"
    server._tenant_slug = "acme"

    async def _no_revalidate():
        return None

    server._revalidate_session = _no_revalidate
    return server


class _GatewayFixture:
    """A real gateway query loop on a loopback port, stubbed at the ROUTER."""

    def __init__(self, router_result, table_columns=None, source_system=None):
        self.router_result = router_result
        self.table_columns = table_columns
        self.source_system = source_system
        self._server = None
        self.port = 0

    async def __aenter__(self):
        async def _fake_execute_query(**_kwargs):
            return self.router_result

        self._saved = jdbc_server.execute_query
        jdbc_server.execute_query = _fake_execute_query

        async def _handle(reader, writer):
            await _harness_startup(reader, writer)
            try:
                handler = _make_handler()
                if self.table_columns is not None:
                    handler._table_columns["modely"] = list(self.table_columns)
                if self.source_system is not None:
                    handler._table_trust_meta["modely"] = {"source_system": self.source_system}
                await handler._query_loop(reader, writer)
            except Exception:  # noqa: BLE001 — client disconnects end the loop
                pass
            finally:
                writer.close()

        self._server = await asyncio.start_server(_handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc):
        jdbc_server.execute_query = self._saved
        self._server.close()
        await self._server.wait_closed()

    async def fetch(self, sql):
        conn = await asyncio.wait_for(
            asyncpg.connect(
                host="127.0.0.1", port=self.port, user="u", database="d",
                password="p", ssl=False, statement_cache_size=0,
            ),
            timeout=15,
        )
        try:
            return await asyncio.wait_for(conn.fetch(sql), timeout=15)
        finally:
            await conn.close(timeout=5)


# ---------------------------------------------------------------------------
# Bug-9433 — the shapes a prepared-statement client could not receive at all
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("projection", [
    "COUNT(*)",
    "COUNT(*) FILTER (WHERE account_type = 'x')",
    "(COUNT(DISTINCT txns) FILTER (WHERE account_type = 'x'))",
    "COUNT(*) FILTER (WHERE account_type = 'x') AS count",
    "COUNT(*) OVER (PARTITION BY account_type)",
])
@pytest.mark.asyncio
async def test_unaliased_aggregate_is_served_to_a_prepared_statement_client(projection):
    """``SELECT COUNT(*)`` — the exact query the Community first-query gate had
    to avoid (deploy/community/.env.example) because the gateway described it as
    zero columns.

    Pre-fix failure (verified on the lane's base SHA): asyncpg raises
    ``ProtocolError: the number of columns in the result row (1) is different
    from what was described (0)``.

    Bug-19676: PostgreSQL types COUNT as int8, also with FILTER or OVER.
    """
    async with _GatewayFixture(
        {"columns": ["count"], "rows": [{"count": 100000}]}
    ) as gw:
        rows = await gw.fetch(f"SELECT {projection} FROM modely")
    assert len(rows) == 1
    assert list(rows[0].keys()) == ["count"], (
        "the aggregate result column was not described"
    )
    assert rows[0]["count"] == 100000
    assert isinstance(rows[0]["count"], int)


@pytest.mark.asyncio
async def test_count_division_keeps_the_routers_exact_numeric_digits_on_jdbc():
    """Bug-13368: the gateway must serve the router's exact decimal as NUMERIC."""
    exact = decimal.Decimal("3333.3333333333333333")
    async with _GatewayFixture(
        {"columns": ["?column?"], "rows": [{"?column?": str(exact)}]}
    ) as gateway:
        rows = await gateway.fetch("SELECT COUNT(*) / 3 FROM modely")
    assert list(rows[0].values()) == [exact]
    assert isinstance(rows[0][0], decimal.Decimal)


@pytest.mark.asyncio
async def test_aliased_aggregate_is_served_under_its_alias():
    async with _GatewayFixture(
        {"columns": ["total"], "rows": [{"total": "42.5"}]}
    ) as gw:
        rows = await gw.fetch("SELECT SUM(amount) AS total FROM modely")
    assert [dict(r) for r in rows] == [{"total": decimal.Decimal("42.5")}]


@pytest.mark.asyncio
@pytest.mark.parametrize("projection,names,values", [
    ("AVG(AMOUNT)", ["avg"], ["15"]),
    ("SUM(amount), AVG(AMOUNT)", ["sum", "avg"], ["30", "15"]),
    ("AVG(aMoUnT), SUM(AMOUNT)", ["avg", "sum"], ["15", "30"]),
    ("ROUND(AVG(AMOUNT) / 7, 2)", ["round"], ["2.14"]),
    ('CAST(AVG(aMoUnT) AS NUMERIC(12,1)) AS "Reported value"', ["Reported value"], ["15.0"]),
])
async def test_case_insensitive_aggregate_metadata_and_values_reach_the_wire(projection, names, values):
    """F1/F2/F3: prepared clients see the router's columns in query order."""
    async with _GatewayFixture({"columns": names, "rows": [values]}) as gw:
        rows = await gw.fetch(f"SELECT {projection} FROM modely")
    assert list(rows[0].keys()) == names
    assert tuple(rows[0]) == tuple(decimal.Decimal(value) for value in values)


@pytest.mark.asyncio
async def test_select_star_is_served_to_a_prepared_statement_client():
    """``SELECT *`` is the commonest BI query shape and was equally broken.

    Pre-fix it also described as zero columns — a blast radius wider than the
    aggregate the bug was filed against.
    """
    async with _GatewayFixture(
        {
            "columns": ["account_type", "amount", "txns"],
            "rows": [{"account_type": "retail", "amount": "12.5", "txns": 3}],
        }
    ) as gw:
        rows = await gw.fetch("SELECT * FROM modely")
    assert len(rows) == 1
    assert list(rows[0].keys()) == ["account_type", "amount", "txns"]
    assert rows[0]["account_type"] == "retail"
    assert rows[0]["amount"] == decimal.Decimal("12.5")
    assert rows[0]["txns"] == 3


@pytest.mark.asyncio
async def test_named_projection_of_numeric_and_integer_round_trips_exactly():
    """Bug-6776's corruption path, closed.

    A NUMERIC column advertises OID 1700, so asyncpg binds a BINARY result
    format for it. Pre-fix the gateway silently downgraded NUMERIC to a text
    payload under that binary format code, and asyncpg failed with
    ``insufficient data in buffer``. The values must now arrive EXACTLY.
    """
    async with _GatewayFixture(
        {
            "columns": ["amount", "txns"],
            "rows": [
                {"amount": "12.5", "txns": 3},
                {"amount": "-0.001", "txns": -7},
                {"amount": "100000", "txns": 0},
            ],
        }
    ) as gw:
        rows = await gw.fetch("SELECT amount, txns FROM modely")
    assert [(r["amount"], r["txns"]) for r in rows] == [
        (decimal.Decimal("12.5"), 3),
        (decimal.Decimal("-0.001"), -7),
        (decimal.Decimal("100000"), 0),
    ]


@pytest.mark.asyncio
async def test_repeated_source_projection_aliases_match_describe_for_prepared_client():
    """Bug-10703: source duplicate labels retain each JDBC projection alias."""
    async with _GatewayFixture(
        {
            "columns": ["base_currency", "base_amount", "base_amount_1"],
            "rows": [{
                "base_currency": "USD",
                "base_amount": "12.5",
                "base_amount_1": "8.25",
            }],
        },
        table_columns=[
            {"name": "base_currency", "data_type": "text"},
            {"name": "base_amount", "data_type": "numeric"},
        ],
    ) as gw:
        rows = await gw.fetch(
            "SELECT base_currency, base_amount AS a, base_amount AS b "
            "FROM project1.modely GROUP BY base_currency"
        )

    assert [list(row.keys()) for row in rows] == [["base_currency", "a", "b"]]
    assert [
        (row["base_currency"], row["a"], row["b"])
        for row in rows
    ] == [("USD", decimal.Decimal("12.5"), decimal.Decimal("8.25"))]


@pytest.mark.asyncio
@pytest.mark.parametrize("names", ["raw", "preserved", "mixed"])
async def test_repeated_calculated_columns_beside_scalar_outputs_match_prepared_shape(names):
    """Bug-10731: mixed direct/scalar occurrences keep each value and described name."""
    columns = ["Country", "First", "Second", "Absolute", "Rounded", "Typed"] if names == "preserved" else [
        "Country" if names == "mixed" else "country_code", "proof_double_amount", "proof_double_amount_1", "Absolute", "Rounded", "Typed"]
    values = ["AE", "12.5", "8.25", "20.75", "20.8", "20.75"]
    async with _GatewayFixture({"columns": columns, "rows": [dict(zip(columns, values))]},
                               table_columns=[{"name": "country_code", "data_type": "text"},
                                              {"name": "proof_double_amount", "data_type": "numeric"}]) as gw:
        rows = await gw.fetch('SELECT country_code AS "Country", proof_double_amount AS "First", proof_double_amount AS "Second", '
                              'ABS(SUM(proof_double_amount)) AS "Absolute", ROUND(SUM(proof_double_amount),1) AS "Rounded", '
                              'CAST(SUM(proof_double_amount) AS DECIMAL(30,2)) AS "Typed" FROM modely GROUP BY country_code')
    assert [list(row.keys()) for row in rows] == [["Country", "First", "Second", "Absolute", "Rounded", "Typed"]]
    assert tuple(rows[0]) == ("AE", decimal.Decimal("12.5"), decimal.Decimal("8.25"), decimal.Decimal("20.75"), decimal.Decimal("20.8"), decimal.Decimal("20.75"))


@pytest.mark.asyncio
async def test_mixed_projection_does_not_accept_another_positions_alias():
    async with _GatewayFixture({"columns": ["Second", "amount", "amount_1", "Absolute"],
                                "rows": [{"Second": "AE", "amount": 12.5, "amount_1": 8.25, "Absolute": 20.75}]}) as gw:
        with pytest.raises(asyncpg.PostgresSyntaxError, match="described column 1"):
            await gw.fetch('SELECT account_type AS "Country",amount AS "First",amount AS "Second", ABS(SUM(amount)) AS "Absolute" FROM modely GROUP BY account_type')


@pytest.mark.asyncio
async def test_repeated_unaliased_projection_matches_describe_for_prepared_client():
    """Bug-10703: duplicate bare outputs retain names and positional values."""
    async with _GatewayFixture(
        {
            "columns": ["base_currency", "base_amount", "base_amount_1"],
            "rows": [{
                "base_currency": "USD",
                "base_amount": "12.5",
                "base_amount_1": "8.25",
            }],
        },
        table_columns=[
            {"name": "base_currency", "data_type": "text"},
            {"name": "base_amount", "data_type": "numeric"},
        ],
    ) as gw:
        rows = await gw.fetch(
            "SELECT base_currency, base_amount, base_amount "
            "FROM project1.modely GROUP BY base_currency"
        )

    assert len(rows) == 1
    assert list(rows[0].keys()) == [
        "base_currency", "base_amount", "base_amount",
    ]
    assert (rows[0][0], rows[0][1], rows[0][2]) == (
        "USD", decimal.Decimal("12.5"), decimal.Decimal("8.25"),
    )


@pytest.mark.asyncio
async def test_repeated_dimensions_with_aggregate_match_describe_for_prepared_client():
    """Bug-10821: unaliased and aliased repeated dims + SUM agree with Describe."""
    async with _GatewayFixture(
        {
            "columns": ["region_code", "region_code_1", "amt"],
            "rows": [{
                "region_code": "LON",
                "region_code_1": "LON",
                "amt": "22547664.95",
            }],
        },
        table_columns=[
            {"name": "region_code", "data_type": "text"},
            {"name": "base_amount", "data_type": "numeric"},
        ],
    ) as gw:
        unaliased = await gw.fetch(
            "SELECT region_code, region_code, SUM(base_amount) AS amt "
            "FROM project1.modely GROUP BY region_code"
        )
        aliased = await gw.fetch(
            "SELECT region_code AS r1, region_code AS r2, SUM(base_amount) AS amt "
            "FROM project1.modely GROUP BY region_code"
        )

    assert len(unaliased) == 1
    assert list(unaliased[0].keys()) == ["region_code", "region_code", "amt"]
    assert (unaliased[0][0], unaliased[0][1], unaliased[0][2]) == (
        "LON", "LON", decimal.Decimal("22547664.95"),
    )
    assert [list(row.keys()) for row in aliased] == [["r1", "r2", "amt"]]
    assert [
        (row["r1"], row["r2"], row["amt"]) for row in aliased
    ] == [("LON", "LON", decimal.Decimal("22547664.95"))]


@pytest.mark.asyncio
@pytest.mark.parametrize("computed_label,repeat_label", [
    ("amount", "country_1"), ("country_1", "country_2"),
])
async def test_repeated_dimensions_with_source_named_aggregate_match_prepared_shape(
    computed_label, repeat_label,
):
    """Bug-11875: a native client receives country, country, sum and all values."""
    async with _GatewayFixture(
        {
            "columns": ["country", repeat_label, computed_label],
            "rows": [{"country": "UK", repeat_label: "UK", computed_label: "1250"}],
        },
        table_columns=[
            {"name": "country", "data_type": "text"},
            {"name": "amount", "data_type": "numeric"},
        ],
    ) as gw:
        rows = await gw.fetch(
            "SELECT country, country, SUM(amount) FROM modely GROUP BY country"
        )
    assert len(rows) == 1
    assert list(rows[0].keys()) == ["country", "country", "sum"]
    assert tuple(rows[0]) == ("UK", "UK", decimal.Decimal("1250"))


@pytest.mark.asyncio
async def test_wide_numeric_reaches_the_client_exactly_l1_b1():
    """L1-B1 — a NUMERIC wider than 28 significant digits stays exact."""
    wide = [
        "999999999999999999999999999999.99",
        "12345678901234567890123456789.123456789",
        "-99999999999999999999999999999999999999",
        "0.1234567890123456789012345678901",
    ]
    async with _GatewayFixture(
        {
            "columns": ["amount"],
            "rows": [{"amount": value} for value in wide],
        }
    ) as gw:
        rows = await gw.fetch("SELECT amount FROM modely")
    assert [row["amount"] for row in rows] == [decimal.Decimal(value) for value in wide]


# ---------------------------------------------------------------------------
# The derivation itself — one function behind Describe and the served shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("part,value", [("WEEK", 52), ("DOW", 0), ("ISODOW", 7)])
async def test_extract_is_numeric_for_the_prepared_client(part, value):
    """Bug-11117: date-part values remain numeric at Describe and Execute."""
    async with _GatewayFixture(
        {"columns": ["part_value", "n"], "rows": [
            {"part_value": value, "n": 4492},
            {"part_value": None, "n": 2},
        ]},
        table_columns=[
            {"name": "business_date", "data_type": "date"},
            {"name": "txns", "data_type": "integer"},
        ],
    ) as gw:
        rows = await gw.fetch(
            f"SELECT EXTRACT({part} FROM business_date) AS part_value, "
            f"SUM(txns) AS n FROM modely GROUP BY EXTRACT({part} FROM business_date)"
        )

    assert list(rows[0].keys()) == ["part_value", "n"]
    assert rows[0]["part_value"] == decimal.Decimal(value)
    assert isinstance(rows[0]["part_value"], decimal.Decimal)
    assert rows[1]["part_value"] is None
    assert [row["n"] for row in rows] == [decimal.Decimal(4492), decimal.Decimal(2)]


def test_extract_names_wrappers_and_text_cast_keep_their_types():
    """The shared numeric rule must not promote a text wrapper around EXTRACT."""
    server = _make_handler()
    server._table_columns["modely"].append({"name": "business_date", "data_type": "date"})
    sql = (
        "SELECT EXTRACT(WEEK FROM business_date), "
        "COALESCE(EXTRACT(DOW FROM business_date), 0) AS day_value, "
        "CAST(EXTRACT(WEEK FROM business_date) AS TEXT) AS week_label, "
        "CONCAT(EXTRACT(WEEK FROM business_date), 'E+5') AS label FROM modely"
    )
    assert server._describe_columns_metadata_only(sql) == [
        ("extract", proto.OID_NUMERIC), ("day_value", proto.OID_NUMERIC),
        ("week_label", proto.OID_TEXT), ("label", proto.OID_TEXT),
    ]
    columns = server._type_columns_from_catalogue(sql, ["extract", "day_value", "week_label", "label"])
    assert [column["type"] for column in columns] == ["numeric", "numeric", "text", "text"]


def test_computed_projections_are_typed_like_the_execute_path():
    """Bug-10297: a provably numeric computed projection is NUMERIC on both
    Describe and Execute; a text-producing one stays TEXT (Bug-5186). The two
    sides share one rule, so they agree."""
    server = _make_handler()
    sql = (
        "SELECT SUM(amount) AS total, CONCAT(account_type, 'x') AS label, "
        "account_type FROM modely GROUP BY account_type"
    )
    shape = server._describe_columns_metadata_only(sql)
    assert shape == [
        ("total", proto.OID_NUMERIC),
        ("label", proto.OID_TEXT),
        ("account_type", proto.OID_TEXT),
    ]
    executed = server._type_columns_from_catalogue(sql, ["total", "label", "account_type"])
    assert [c["type"] for c in executed] == ["numeric", "text", "text"]


@pytest.mark.parametrize("function, oid", [
    ("PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY business_date)", proto.OID_DATE),
    ("PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY account_type)", proto.OID_TEXT),
    ("MODE() WITHIN GROUP (ORDER BY account_type)", proto.OID_TEXT),
    ("PERCENTILE_DISC(ARRAY[0.1, 0.5]) WITHIN GROUP (ORDER BY amount)", proto.OID_TEXT),
])
def test_a_percentile_has_the_type_of_the_values_it_orders(function, oid):
    """Bug-19646: a value that is no number is not announced as one."""
    server = _make_handler()
    server._table_columns["modely"].append({"name": "business_date", "data_type": "date"})
    assert server._describe_columns_metadata_only(f"SELECT {function} AS n FROM modely") == [("n", oid)]


def test_unaliased_expressions_get_postgresql_names():
    server = _make_handler()
    assert server._describe_columns_metadata_only("SELECT COUNT(*) FROM modely") == [
        ("count", proto.OID_INT8)
    ]
    assert server._describe_columns_metadata_only("SELECT SUM(amount) FROM modely") == [
        ("sum", proto.OID_NUMERIC)
    ]
    assert server._describe_columns_metadata_only(
        "SELECT amount + 1 FROM modely"
    ) == [("?column?", proto.OID_NUMERIC)]


@pytest.mark.asyncio
async def test_a_filter_window_or_ordered_set_keeps_the_function_name():
    """Bug-19648: PostgreSQL names the column after the function, also when a
    FILTER, OVER, WITHIN GROUP or brackets surround it, and repeats a name."""
    sql = (
        "SELECT SUM(amount), SUM(amount) FILTER (WHERE txns > 1), "
        "(COUNT(*) FILTER (WHERE txns > 1)), SUM(amount) OVER (PARTITION BY account_type), "
        "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount) FILTER (WHERE txns > 1), "
        "PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY amount), MODE() WITHIN GROUP (ORDER BY amount), "
        "SUM(amount) FILTER (WHERE txns > 1) + 1 FROM modely"
    )
    source = [f"f{i}_" for i in range(8)]
    async with _GatewayFixture(
        {"columns": source, "rows": [{name: str(i) for i, name in enumerate(source)}]}
    ) as gw:
        rows = await gw.fetch(sql)
    assert list(rows[0].keys()) == [
        "sum", "sum", "count", "sum", "percentile_cont", "percentile_disc", "mode", "?column?"]
    assert [int(value) for value in rows[0].values()] == list(range(8))


@pytest.mark.asyncio
async def test_an_unnamed_function_column_has_the_name_the_client_wrote():
    """Bug-19652: the client got the SQL parser's own name, as group_concat."""
    calls = {
        "STRING_AGG(account_type, 'é')": "string_agg",
        "BOOL_AND(txns > 1)": "bool_and",
        "Date_Trunc ('month', business_date)": "date_trunc",
        "SUBSTR(account_type, 1, 2)": "substr",
        "CEILING(amount)": "ceiling",
        "TRIM(account_type)": "btrim",
        "my_function(amount)": "my_function",
        'tools."My Function"(amount)': "My Function",
        "BOOL_OR(txns > 1) FILTER (WHERE amount > 1)": "bool_or",
        "txns > 1 AND amount > 1": "?column?",
        # Bug-19655: a cast, CASE and scalar subquery take the name inside them.
        "CAST(txns AS int)": "txns",
        "txns::text": "txns",
        "CAST(STRING_AGG(account_type, ',') AS varchar(20))": "string_agg",
        "CAST(1 AS int)": "int4",
        "DATE '2024-01-01'": "date",
        "CASE WHEN txns > 1 THEN 1 ELSE amount END": "amount",
        "CASE WHEN txns > 1 THEN 1 ELSE 2 END": "case",
        "(SELECT MAX(amount) FROM modely)": "max",
        "(SELECT amount AS top FROM modely)": "top",
        "date_part('year', business_date)": "date_part",
        "EXTRACT(year FROM business_date)": "extract",
        "MOD(txns, 2)": "mod",
        "txns % 2": "?column?",
    }
    source = [f"f{i}_" for i in range(len(calls))]
    async with _GatewayFixture(
        {"columns": source, "rows": [dict.fromkeys(source, "1") | {"f2_": "2024-01-01T00:00:00Z", "f14_": "2024-01-01"}]},
        table_columns=[{"name": "account_type", "data_type": "text"}, {"name": "txns", "data_type": "bigint"},
                       {"name": "amount", "data_type": "numeric"}, {"name": "business_date", "data_type": "date"}],
    ) as gw:
        # The wide character in the first call must not shift the names after it.
        rows = await gw.fetch(f"SELECT {', '.join(calls)} FROM modely")
    assert list(rows[0].keys()) == list(calls.values())


@pytest.mark.parametrize("sql", [
    "SELECT SUM(amount) FILTER (WHERE account_type = 'x') AS n FROM modely",
    "SELECT SUM(amount) / NULLIF(SUM(txns), 0) AS n FROM modely",
    "SELECT SUM(amount) OVER (PARTITION BY account_type) AS n FROM modely",
    "SELECT CASE WHEN txns > 0 THEN amount ELSE 0 END AS n FROM modely",
    "SELECT GREATEST(SUM(amount), SUM(txns)) AS n FROM modely",
    "SELECT RANK() OVER (ORDER BY amount) AS n FROM modely",
    "SELECT LAG(amount) OVER (ORDER BY txns) AS n FROM modely",
    "SELECT LEAD(amount) OVER (ORDER BY txns) AS n FROM modely",
    "SELECT NTH_VALUE(amount, 2) OVER (ORDER BY txns) AS n FROM modely",
    "SELECT q.n FROM (SELECT ROW_NUMBER() OVER (ORDER BY amount) AS n FROM modely) q",
    "SELECT SUM(amount) AS n FROM modely UNION ALL SELECT SUM(amount) AS n FROM modely",
    "SELECT amount * v.multiplier AS n FROM modely CROSS JOIN (VALUES (1.0)) v(multiplier)",
    "SELECT PERCENTILE_DISC(0.28) WITHIN GROUP (ORDER BY amount) AS n FROM modely",
    "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY amount DESC) AS n FROM modely",
    "SELECT MODE() WITHIN GROUP (ORDER BY txns) AS n FROM modely",
    "SELECT PERCENTILE_DISC(0.28) WITHIN GROUP (ORDER BY x) FILTER (WHERE x > 0) AS n FROM "
    "(SELECT txns AS x FROM modely UNION ALL SELECT txns + 12 AS x FROM modely) AS sales",
])
@pytest.mark.asyncio
async def test_computed_numbers_keep_their_type_for_prepared_clients(sql):
    """Bug-13239/Bug-13100: Describe and served values agree on numeric types."""
    async with _GatewayFixture({"columns": ["n"], "rows": [{"n": "2.5"}]}) as gw:
        rows = await gw.fetch(sql)
    assert [dict(row) for row in rows] == [{"n": decimal.Decimal("2.5")}]
    assert isinstance(rows[0]["n"], decimal.Decimal)


@pytest.mark.asyncio
async def test_simple_query_returns_postgresql_timestamp_text():
    """Bug-13239: a real simple-query client receives an intact UTC instant."""
    result = {"columns": ["bucket"], "column_types": {"bucket": "timestamp"},
              "rows": [{"bucket": "2024-01-01T00:00:00Z"}]}
    columns = [{"name": "event_day", "data_type": "date"}]
    async with _GatewayFixture(result, table_columns=columns) as gateway:
        reader, writer = await asyncio.open_connection("127.0.0.1", gateway.port)
        async def read_response():
            values = []
            while True:
                kind = await asyncio.wait_for(reader.readexactly(1), 5)
                length = struct.unpack("!I", await reader.readexactly(4))[0]
                payload = await reader.readexactly(length - 4)
                assert kind != b"E", payload
                if kind == b"D":
                    size = struct.unpack("!i", payload[2:6])[0]
                    values.append(payload[6:6 + size].decode())
                if kind == b"Z":
                    return values
        try:
            startup = struct.pack("!I", 196608) + b"user\x00u\x00database\x00d\x00\x00"
            writer.write(struct.pack("!I", len(startup) + 4) + startup)
            await writer.drain()
            await read_response()
            sql = b"SELECT DATE_TRUNC('month', event_day) AS bucket FROM modely\x00"
            writer.write(b"Q" + struct.pack("!I", len(sql) + 4) + sql)
            await writer.drain()
            values = await read_response()
            assert [datetime.strptime(value, "%Y-%m-%d %H:%M:%S%z") for value in values] == [
                datetime(2024, 1, 1, tzinfo=timezone.utc),
            ]
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.parametrize(("source_type", "expected_oid"), [
    ("date", proto.OID_TIMESTAMPTZ),
    ("timestamp", proto.OID_TIMESTAMP),
    ("timestamptz", proto.OID_TIMESTAMPTZ),
])
def test_date_trunc_keeps_the_postgresql_timestamp_type(source_type, expected_oid):
    """Bug-13239: computed temporal results must not become text or DATE."""
    server = _make_handler()
    server._table_columns["modely"].append({"name": "event_day", "data_type": source_type})
    sql = "SELECT DATE_TRUNC('month', event_day) AS bucket FROM modely"
    assert server._describe_columns_metadata_only(sql) == [("bucket", expected_oid)]
    shape, error = server._conform_result_shape(sql, [("bucket", proto.OID_TEXT)])
    assert error is None
    assert shape == [("bucket", expected_oid)]


@pytest.mark.parametrize("sql, column_types, output, value", [
    ("SELECT event_day - shipped_day AS lag FROM modely",
     [("event_day", "date"), ("shipped_day", "date")], "lag", "3"),
    ("SELECT event_at - shipped_at AS lag FROM modely",
     [("event_at", "timestamp"), ("shipped_at", "timestamp")], "lag", "1 day"),
    ("SELECT event_day AS at_time FROM modely UNION SELECT event_at FROM modely",
     [("event_day", "date"), ("event_at", "timestamp")],
     "at_time", "2024-01-01T05:06:07Z"),
])
@pytest.mark.asyncio
async def test_unreliable_temporal_annotation_is_served_as_text(
    sql, column_types, output, value,
):
    table_columns = [
        {"name": name, "data_type": data_type}
        for name, data_type in column_types
    ]
    handler = _make_handler()
    handler._table_columns["modely"] = table_columns
    assert handler._describe_columns_metadata_only(sql) == [(output, proto.OID_TEXT)]
    async with _GatewayFixture(
        {"columns": [output], "rows": [{output: value}]},
        table_columns=table_columns,
    ) as gateway:
        rows = await gateway.fetch(sql)
    assert list(rows[0].values()) == [value]


@pytest.mark.asyncio
async def test_where_date_subtraction_does_not_change_date_trunc_output_type():
    """Bug-13302: a WHERE predicate cannot change an unrelated BI result type."""
    columns = [
        {"name": "event_day", "data_type": "date"},
        {"name": "shipped_day", "data_type": "date"},
    ]
    sql = (
        "SELECT DATE_TRUNC('month', event_day) AS bucket FROM modely "
        "WHERE event_day - shipped_day > 0"
    )
    async with _GatewayFixture(
        {"columns": ["bucket"], "rows": [{"bucket": "2024-01-01T00:00:00Z"}]},
        table_columns=columns,
    ) as gateway:
        rows = await gateway.fetch(sql)
    assert rows[0]["bucket"] == datetime(2024, 1, 1, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_cte_date_column_keeps_type_beside_date_subtraction():
    """Bug-13302: an untouched CTE date remains a date beside subtraction."""
    columns = [
        {"name": "event_day", "data_type": "date"},
        {"name": "shipped_day", "data_type": "date"},
    ]
    sql = (
        "WITH q AS (SELECT event_day, event_day - shipped_day AS lag FROM modely) "
        "SELECT event_day, lag FROM q"
    )
    async with _GatewayFixture(
        {"columns": ["event_day", "lag"], "rows": [{"event_day": "2024-01-02", "lag": "3"}]},
        table_columns=columns,
    ) as gateway:
        rows = await gateway.fetch(sql)
    assert rows[0]["event_day"] == datetime(2024, 1, 2).date()
    assert rows[0]["lag"] == "3"


def test_reliable_date_arithmetic_and_same_type_union_keep_date_oid():
    handler = _make_handler()
    handler._table_columns["modely"].append({"name": "event_day", "data_type": "date"})
    assert handler._describe_columns_metadata_only(
        "SELECT event_day - 1 AS previous_day FROM modely"
    ) == [("previous_day", proto.OID_DATE)]
    assert handler._describe_columns_metadata_only(
        "SELECT event_day AS day FROM modely UNION SELECT event_day FROM modely"
    ) == [("day", proto.OID_DATE)]


def test_bug_10296_nested_statements_are_described_not_nodata():
    """A derived table or CTE was answered with NoData ("returns no rows");
    asyncpg then failed with ProtocolError on the row that arrived."""
    server = _make_handler()
    assert server._describe_columns_metadata_only(
        "SELECT COUNT(1) FROM (SELECT account_type FROM modely GROUP BY account_type) AS t"
    ) == [("count", proto.OID_INT8)]
    assert server._describe_columns_metadata_only(
        "WITH q AS (SELECT account_type FROM modely WHERE account_type = 'x') "
        "SELECT COUNT(*) AS n FROM q"
    ) == [("n", proto.OID_INT8)]
    assert server._describe_columns_metadata_only(
        "SELECT * FROM (SELECT account_type, SUM(amount) AS s FROM modely "
        "GROUP BY account_type) t"
    ) == [("account_type", proto.OID_TEXT), ("s", proto.OID_NUMERIC)]
    # An unknown relation or column still cannot be typed.
    assert server._describe_columns_metadata_only(
        "SELECT COUNT(*) FROM (SELECT x FROM other) t"
    ) is None
    assert server._describe_columns_metadata_only(
        "SELECT nope FROM (SELECT account_type FROM modely) t"
    ) is None


@pytest.mark.asyncio
async def test_bug_10296_nested_statement_is_served_to_a_prepared_statement_client():
    async with _GatewayFixture(
        {"columns": ["count"], "rows": [{"count": 5}]}
    ) as gw:
        rows = await gw.fetch(
            "SELECT COUNT(1) FROM (SELECT account_type FROM modely "
            "GROUP BY account_type) AS t"
        )
    assert [dict(r) for r in rows] == [{"count": 5}]


def test_bug_10308_nested_kpi_queries_with_quoted_names_are_described():
    """Power BI DirectQuery quotes every name ("modely$KPIs"); quoted names are
    case-sensitive, so the lower-case schema never resolved and Describe
    answered NoData for its nested $KPIs statements."""
    server = _make_handler()
    server._table_columns["modely$KPIs"] = [
        {"name": "kpi_name", "data_type": "text"},
        {"name": "value", "data_type": "float8"},
        {"name": "status_label", "data_type": "text"},
    ]
    assert server._describe_columns_metadata_only(
        'select min("rows"."kpi_name") as "a0" from ( select "kpi_name" '
        'from "project1"."modely$KPIs" "$Table" ) "rows"'
    ) == [("a0", proto.OID_TEXT)]
    assert server._describe_columns_metadata_only(
        'select "_"."kpi_name" from ( select "rows"."kpi_name" as "kpi_name" '
        'from ( select "kpi_name" from "project1"."modely$KPIs" "$Table" ) "rows" '
        'group by "kpi_name" ) "_" order by "_"."kpi_name" limit 101'
    ) == [("kpi_name", proto.OID_TEXT)]


def test_bug_10308_nested_query_keeps_a_mixed_case_column_name():
    server = _make_handler()
    server._table_columns["modely"].append({"name": "Total_Value_ytd", "data_type": "numeric"})
    assert server._describe_columns_metadata_only(
        'SELECT "t"."Total_Value_ytd" FROM (SELECT "Total_Value_ytd" FROM modely) "t"'
    ) == [("Total_Value_ytd", proto.OID_NUMERIC)]


def test_shape_is_still_declined_when_it_cannot_be_derived():
    """The conservative path survives: a multi-relation join has no single
    catalogue to type from, so the executed result stays authoritative."""
    server = _make_handler()
    assert server._describe_columns_metadata_only(
        "SELECT a.account_type FROM modely a JOIN other b ON true"
    ) is None
    assert server._describe_columns_metadata_only(
        "SELECT table_name FROM information_schema.tables"
    ) is None


# ---------------------------------------------------------------------------
# Fail-closed reconciliation — Bug-6776
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sql", [
    "SELECT * FROM modely",
    "WITH q AS (SELECT * FROM modely) SELECT * FROM q",
])
@pytest.mark.asyncio
async def test_star_uses_router_projection_while_explicit_alias_remains_typed(sql):
    from src.router_client import _governed_variant_columns

    server = _make_handler()
    server._table_columns["modely"].append({
        "name": "shared_account", "data_type": "text", "is_star_column": False,
    })
    # A composite measure is answered by name and is not part of the star.
    server._table_columns["modely"] += await _governed_variant_columns(
        model={}, mid="m", jwt_token="jwt", table_name="modely", persona={}, include_hidden=False,
        deployed_version_id="v", dimensions=[], kpis=[], column_rows={}, uda_rows={},
        measures=[{"id": "gap", "name": "gap", "data_type": "numeric", "is_star_column": False}],
        field_surface={"dimensions": set(), "measures": {"gap"}, "hierarchies": set()},
    )
    described = server._describe_columns_metadata_only(sql)
    assert [name for name, _oid in described] == ["account_type", "amount", "txns"]
    assert server._conform_result_shape(sql, described) == (described, None)
    assert server._describe_columns_metadata_only("SELECT shared_account FROM modely") == [
        ("shared_account", proto.OID_TEXT),
    ]
    assert server._describe_columns_metadata_only("SELECT gap FROM modely") == [("gap", proto.OID_NUMERIC)]


def test_arity_disagreement_fails_closed_rather_than_serving_rows():
    """If the executed result carries a different number of columns from the
    shape Describe advertised, the gateway must ERROR. Serving the rows anyway
    is the Bug-6776 path: the client decodes them against the descriptor it was
    given and gets garbage."""
    server = _make_handler()
    conformed, err = server._conform_result_shape(
        "SELECT account_type, amount FROM modely",
        [("account_type", proto.OID_TEXT)],  # executed: only ONE column
    )
    assert conformed is None
    assert err is not None
    assert err[1] == "42601"
    assert "2 column(s)" in err[0] and "1" in err[0]


def test_column_order_disagreement_fails_closed():
    """A name mismatch at a position the gateway did NOT derive as computed
    means the executed ORDER differs — relabelling would move values between
    columns, so it refuses instead."""
    server = _make_handler()
    conformed, err = server._conform_result_shape(
        "SELECT account_type, amount FROM modely",
        [("amount", proto.OID_NUMERIC), ("account_type", proto.OID_TEXT)],
    )
    assert conformed is None
    assert err is not None
    assert err[1] == "42601"


def test_conform_is_inert_when_the_shape_cannot_be_derived():
    """A catalogue query types itself; the conform step must not touch it."""
    server = _make_handler()
    executed = [("table_name", proto.OID_TEXT), ("n", proto.OID_INT4)]
    conformed, err = server._conform_result_shape(
        "SELECT table_name, n FROM information_schema.tables", executed,
    )
    assert err is None
    assert conformed == executed


def test_conform_relabels_a_computed_position_without_moving_values():
    """The one position the gateway is allowed to rename is a computed one:
    the connector names it (``count`` on PostgreSQL, ``f0_`` on BigQuery) and
    the gateway commits to one PostgreSQL-shaped answer on both."""
    server = _make_handler()
    conformed, err = server._conform_result_shape(
        "SELECT account_type, COUNT(*) FROM modely GROUP BY account_type",
        [("account_type", proto.OID_TEXT), ("f0_", proto.OID_TEXT)],
    )
    assert err is None
    assert conformed == [("account_type", proto.OID_TEXT), ("count", proto.OID_INT8)]


@pytest.mark.asyncio
async def test_cte_self_join_preserves_duplicate_postgres_labels_and_values():
    """Bug-13365: Describe and Execute both retain repeated output label s."""
    sql = (
        "WITH q AS (SELECT account_type, SUM(amount) AS s FROM modely GROUP BY account_type) "
        "SELECT a.account_type, a.s, b.s FROM q a JOIN q b "
        "ON a.account_type <> b.account_type"
    )
    result = {
        "columns": ["account_type", "s", "s_1"],
        "rows": [{"account_type": "retail", "s": "12.5", "s_1": "27.0"}],
    }
    async with _GatewayFixture(result, source_system="postgresql") as gateway:
        rows = await gateway.fetch(sql)
    assert list(rows[0].keys()) == ["account_type", "s", "s"]
    assert list(rows[0].values()) == ["retail", decimal.Decimal("12.5"), decimal.Decimal("27.0")]


@pytest.mark.asyncio
@pytest.mark.parametrize("sql, labels, returned, values, expected", [
    ("SELECT amount AS a, amount AS a FROM modely", ["a", "a"],
     ["a", "a_1"], ["12.5", "8.25"], [decimal.Decimal("12.5"), decimal.Decimal("8.25")]),
    ("SELECT amount AS a, txns AS a FROM modely", ["a", "a"],
     ["a", "a_1"], ["12.5", 7], [decimal.Decimal("12.5"), 7]),
    ("SELECT amount AS a, account_type AS a FROM modely", ["a", "a"],
     ["a", "a_1"], ["1E+5", "1E+5"], [decimal.Decimal("100000"), "1E+5"]),
    ("SELECT amount AS a, txns AS a, account_type AS a_1 FROM modely", ["a", "a", "a_1"],
     ["a", "a_2", "a_1"], ["12.5", 7, "Retail"], [decimal.Decimal("12.5"), 7, "Retail"]),
    ("SELECT amount AS a, account_type AS a_1, txns AS a FROM modely", ["a", "a_1", "a"],
     ["a", "a_1", "a_2"], ["12.5", "Retail", 7], [decimal.Decimal("12.5"), "Retail", 7]),
])
async def test_repeated_output_aliases_keep_describe_order_and_values(sql, labels, returned, values, expected):
    """Bug-11829: the client's repeated labels survive executor disambiguation."""
    async with _GatewayFixture({"columns": returned, "rows": [dict(zip(returned, values))]}) as gw:
        rows = await gw.fetch(sql)
    assert len(rows) == 1
    assert list(rows[0].keys()) == labels
    # Record values are read by position: converting to dict would lose repeats.
    assert list(rows[0].values()) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("returned", [["a", "a_1", "a_2"], ["a", "unrelated", "a_1"]])
async def test_repeated_aliases_still_reject_incorrect_positional_names(returned):
    """A genuine a_1 reserves its label; the repeated a must arrive as a_2."""
    sql = "SELECT amount AS a, txns AS a, account_type AS a_1 FROM modely"
    async with _GatewayFixture({"columns": returned,
                               "rows": [dict(zip(returned, ["12.5", 7, "Retail"]))]}) as gw:
        with pytest.raises(asyncpg.PostgresSyntaxError) as refusal:
            await gw.fetch(sql)
    assert refusal.value.sqlstate == "42601"
