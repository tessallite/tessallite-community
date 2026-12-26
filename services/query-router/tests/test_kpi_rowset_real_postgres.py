"""KPI rowset values, result types, and errors against disposable PostgreSQL."""

import pytest


@pytest.mark.integration
@pytest.mark.asyncio
async def test_sql11_numeric_values_and_types_match_disposable_postgres():
    """Compare the shared KPI evaluator with the CI-owned scratch PostgreSQL."""
    import asyncpg
    from sqlalchemy.engine import make_url
    from shared.tests.real_pg import require_real_pg_urls
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    (dsn,) = require_real_pg_urls("TESSALLITE_ROUND_TRIP_TEST_DB_URL")
    url = make_url(dsn)
    conn = await asyncpg.connect(
        host=url.host or "127.0.0.1", port=url.port or 5432,
        database=url.database, user=url.username, password=url.password,
    )
    source = [
        {"name": "status", "data_type": "int4"},
        {"name": "v", "data_type": "real"},
    ]
    input_rows = [[1, 16777216.0], [2, 1.0], [3, 1.0]]
    try:
        await conn.execute('CREATE TEMP TABLE "m$KPIs" (status integer, v real)')
        await conn.executemany('INSERT INTO "m$KPIs" VALUES ($1, $2)', input_rows)
        cases = [
            ('SELECT CAST(2147483647 AS BIGINT) + 1 AS x FROM "m$KPIs" LIMIT 1', "int8", 20),
            ('SELECT CAST(16777217 AS REAL) + CAST(1 AS REAL) AS x FROM "m$KPIs" LIMIT 1', "float4", 700),
            ('SELECT CAST(16777216 AS REAL) + CAST(1 AS REAL) + CAST(1 AS REAL) AS x FROM "m$KPIs" LIMIT 1', "float4", 700),
            ('SELECT CASE WHEN TRUE THEN CAST(16777217 AS REAL) + CAST(1 AS REAL) ELSE 0 END AS x FROM "m$KPIs" LIMIT 1', "float4", 700),
            ('SELECT SUM(CAST(16777217 AS REAL) + CAST(1 AS REAL)) AS x FROM "m$KPIs"', "float4", 700),
            ('SELECT SUM(v) AS x FROM "m$KPIs"', "float4", 700),
            ('SELECT AVG(v) AS x FROM "m$KPIs"', "float8", 701),
            ('SELECT CAST(16777217 AS REAL) + 1 AS x FROM "m$KPIs" LIMIT 1', "float8", 701),
            ('SELECT CAST(16777217 AS NUMERIC) + CAST(0 AS REAL) AS x FROM "m$KPIs" LIMIT 1', "float8", 701),
            ('SELECT SUM(CAST(16777217 AS REAL) + 1) AS x FROM "m$KPIs"', "float8", 701),
        ]
        for sql, expected_kind, expected_oid in cases:
            statement = await conn.prepare(sql)
            native = await statement.fetch()
            assert native
            native_value = native[0][0]
            native_oid = statement.get_attributes()[0].type.oid
            columns, rows, error = evaluate_kpi_query(sql, source, input_rows)
            assert error is None, (sql, error)
            assert rows == [[native_value]], (sql, rows, native_value)
            actual_kind = {20: "int8", 700: "float4", 701: "float8"}[native_oid]
            assert columns == [{"name": "x", "type": actual_kind}], (sql, columns, native_oid)
            print(
                f"SQL11_NATIVE_ORACLE sql={sql!r} value={native_value!r} "
                f"native_oid={native_oid} native_kind={actual_kind} shared_kind={columns[0]['type']} PASS"
            )
            if expected_kind is not None:
                assert (actual_kind, native_oid) == (expected_kind, expected_oid), sql

        overflow = 'SELECT CAST(2147483647 AS INTEGER) + CAST(1 AS INTEGER) FROM "m$KPIs" LIMIT 1'
        with pytest.raises(asyncpg.PostgresError) as native_error:
            await conn.fetch(overflow)
        assert native_error.value.sqlstate == "22003"
        _, rows, error = evaluate_kpi_query(overflow, source, input_rows)
        assert rows == [] and error is not None and "integer out of range" in error
        print(
            f"SQL11_NATIVE_ORACLE sql={overflow!r} native_error={str(native_error.value)!r} "
            f"native_sqlstate={native_error.value.sqlstate} shared_error={error!r} PASS"
        )
    finally:
        await conn.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_scorecard_real_boundaries_match_postgres():
    import asyncpg
    from sqlalchemy.engine import make_url
    from shared.tests.real_pg import require_real_pg_urls
    from shared.semantic.kpi_rowset import evaluate_kpi_query, infer_kpi_query_output_types

    (dsn,) = require_real_pg_urls("TESSALLITE_ROUND_TRIP_TEST_DB_URL")
    url = make_url(dsn)
    conn = await asyncpg.connect(
        host=url.host, port=url.port or 5432, database=url.database,
        user=url.username, password=url.password,
    )
    columns = [{"name": "status", "data_type": "int4"}, {"name": "v", "data_type": "real"}]
    try:
        await conn.execute('CREATE TEMP TABLE "m$KPIs" (status integer, v real)')
        for values in ([16777216.0, 1.0, 1.0, None, None], [1e20, 1.0, 1.0, None, None]):
            # Let PostgreSQL store each value at REAL precision before either
            # evaluator sees it, including the cancellation-sensitive input.
            await conn.execute('TRUNCATE "m$KPIs"')
            await conn.executemany('INSERT INTO "m$KPIs" VALUES ($1, $2)', enumerate(values, 1))
            inputs = [list(row) for row in await conn.fetch('SELECT * FROM "m$KPIs" ORDER BY status')]
            for aggregate, kind in (("SUM", "float4"), ("AVG", "float8")):
                sql = (f'SELECT {aggregate}(v) OVER (ORDER BY status ROWS BETWEEN 1 PRECEDING '
                       'AND CURRENT ROW) AS x FROM "m$KPIs" ORDER BY status')
                native = [list(row) for row in await conn.fetch(sql)]
                meta, rows, error = evaluate_kpi_query(sql, columns, inputs)
                assert error is None, (sql, error)
                assert rows == native
                assert rows[-3:] == ([[2.0], [1.0], [None]] if aggregate == "SUM" else [[1.0], [1.0], [None]])
                assert meta == [{"name": "x", "type": kind}]

        await conn.execute('TRUNCATE "m$KPIs"')
        await conn.executemany(
            'INSERT INTO "m$KPIs" VALUES ($1, $2)',
            zip([1, 2, 3, 4, 100], [-3e38, 3e38, 3e38, -3e38, 1.0]),
        )
        inputs = [list(row) for row in await conn.fetch('SELECT * FROM "m$KPIs" ORDER BY status')]
        for aggregate, kind in (("SUM", "float4"), ("AVG", "float8")):
            sql = (f'SELECT {aggregate}(v) OVER (ORDER BY status RANGE BETWEEN 10 PRECEDING '
                   'AND CURRENT ROW) AS x FROM "m$KPIs" ORDER BY status')
            native = [list(row) for row in await conn.fetch(sql)]
            meta, rows, error = evaluate_kpi_query(sql, columns, inputs)
            assert error is None and rows == native, (sql, rows, error, native)
            assert rows[-1] == [1.0]
            assert meta == [{"name": "x", "type": kind}]

        expressions = [
            'COALESCE(16777217::NUMERIC, 0::REAL)',
            'CASE WHEN TRUE THEN 16777217::NUMERIC ELSE 0::REAL END',
            'CASE WHEN FALSE THEN 0::REAL ELSE 16777217::NUMERIC END',
            'CAST(1e-40 AS REAL)', 'CAST(-1e-40 AS REAL)', 'CAST(0 AS REAL)',
        ]
        queries = [f'SELECT {expression} AS x FROM "m$KPIs" LIMIT 1' for expression in expressions]
        for exact in ("INTEGER", "NUMERIC", "BIGINT"):
            lhs, rhs = f"16777217::{exact}", "16777216::REAL"
            for left, right in ((lhs, rhs), (rhs, lhs)):
                for predicate in (f"{left} BETWEEN {right} AND {right}",
                                  f'{left} IN (SELECT {right} FROM "m$KPIs")'):
                    queries.extend([
                        f'SELECT {predicate} AS x FROM "m$KPIs" LIMIT 1',
                        f'SELECT status FROM "m$KPIs" WHERE {predicate} ORDER BY status',
                        f'SELECT status FROM "m$KPIs" WHERE NOT ({predicate}) ORDER BY status',
                    ])
                queries.append(f'SELECT NULLIF({left}, {right}) AS x FROM "m$KPIs" LIMIT 1')
        queries.extend([
            "SELECT CASE t.status WHEN 'A' THEN 1 ELSE 0 END AS x "
            'FROM (SELECT CAST(\'A\' AS TEXT) AS status FROM "m$KPIs") t',
            "SELECT CASE 'A' WHEN t.status THEN 1 ELSE 0 END AS x "
            'FROM (SELECT CAST(\'A\' AS TEXT) AS status FROM "m$KPIs") t',
            'SELECT NULLIF(1::INTEGER, 2::BIGINT) AS x FROM "m$KPIs" LIMIT 1',
            'SELECT NULLIF(1::INTEGER, 2::NUMERIC) AS x FROM "m$KPIs" LIMIT 1',
            'SELECT NULLIF(1::REAL, 2::DOUBLE PRECISION) AS x FROM "m$KPIs" LIMIT 1',
            'SELECT CASE ROW_NUMBER() OVER (ORDER BY status) WHEN 1::NUMERIC THEN 1 '
            'WHEN 2::REAL THEN 2 ELSE 3 END AS x FROM "m$KPIs" ORDER BY status',
            'SELECT CASE SUM(status) WHEN 110::NUMERIC THEN 1 WHEN 0::REAL THEN 2 '
            'ELSE 3 END AS x FROM "m$KPIs"',
            'SELECT CASE status WHEN status THEN 1 WHEN status / (status - status) '
            'THEN 2 ELSE 3 END AS x FROM "m$KPIs" ORDER BY status',
        ])
        for selector in ("9007199254740993::BIGINT", "9007199254740993::NUMERIC", "NULL::BIGINT"):
            for arms in (
                "WHEN 9007199254740993::NUMERIC THEN 1 WHEN 0::REAL THEN 2",
                "WHEN 0::REAL THEN 2 WHEN 9007199254740993::NUMERIC THEN 1",
            ):
                queries.append(f'SELECT CASE {selector} {arms} ELSE 3 END AS x FROM "m$KPIs" LIMIT 1')
        for subject, low, high in (
            ("2::REAL", "3::REAL", "1::REAL"),
            ("2::REAL", "1::REAL", "3::REAL"),
            ("0::REAL", "3::REAL", "1::REAL"),
            ("3::REAL", "3::REAL", "1::REAL"),
            ("NULL::REAL", "3::REAL", "1::REAL"),
            ("2::REAL", "NULL::REAL", "1::REAL"),
            ("16777217::BIGINT", "16777218::REAL", "16777216::REAL"),
            ("9007199254740993::BIGINT", "9007199254740993::NUMERIC", "0::REAL"),
        ):
            predicate = f"{subject} BETWEEN SYMMETRIC {low} AND {high}"
            queries.extend([
                f'SELECT {predicate} AS x FROM "m$KPIs" LIMIT 1',
                f'SELECT status FROM "m$KPIs" WHERE {predicate} ORDER BY status',
                f'SELECT status FROM "m$KPIs" WHERE NOT ({predicate}) ORDER BY status',
            ])
        for operation in ("UNION", "UNION ALL", "INTERSECT", "EXCEPT"):
            inner = ('SELECT 1 AS x, 2 AS x FROM "m$KPIs" UNION '
                     'SELECT 1 AS x, 3 AS x FROM "m$KPIs"')
            other = 'SELECT 1 AS x, 4 AS x FROM "m$KPIs"'
            for left, right in ((f"({inner})", other), (other, f"({inner})")):
                compound = f"{left} {operation} {right}"
                queries.extend([
                    f'SELECT * FROM ({compound}) s ORDER BY 1, 2',
                    f'SELECT COUNT(*) AS n FROM ({compound}) s',
                ])
        for label in ('"X"', '"_kpi_col_0"'):
            compound = (f'SELECT 1 AS {label}, 2 AS {label} FROM "m$KPIs" UNION '
                        'SELECT 1, 3 FROM "m$KPIs" UNION SELECT 1, 4 FROM "m$KPIs"')
            queries.append(f'SELECT s.*, s.* FROM ({compound}) s ORDER BY 1, 2')
        # Renaming a completed set must retain aliases used by its inputs and
        # by its own ORDER BY/LIMIT before outer membership is evaluated.
        for inner in (
            'SELECT status AS x, SUM(status) AS x FROM "m$KPIs" GROUP BY status',
            '(SELECT status AS x, SUM(status) AS y FROM "m$KPIs" GROUP BY x ORDER BY y DESC LIMIT 1)',
            '(SELECT status AS x, 2 AS y FROM "m$KPIs" UNION SELECT 1, 3 FROM "m$KPIs" ORDER BY y DESC LIMIT 1)',
        ):
            compound = f'{inner} UNION SELECT 1, 3 FROM "m$KPIs" UNION SELECT 1, 4 FROM "m$KPIs"'
            queries.extend([f'SELECT * FROM ({compound}) s ORDER BY 1, 2',
                            f'SELECT COUNT(*) AS n FROM ({compound}) s'])
        for operation in ("UNION", "INTERSECT", "EXCEPT"):
            derived = (f'SELECT 16777217::INTEGER AS x FROM "m$KPIs" {operation} '
                       'SELECT 16777216::REAL AS x FROM "m$KPIs"')
            queries.extend([f'SELECT x FROM ({derived}) s', f'SELECT COUNT(*) AS n FROM ({derived}) s'])
            for inner_operation in ("EXCEPT", "INTERSECT"):
                inner = (f'SELECT 16777217::INTEGER AS x FROM "m$KPIs" {inner_operation} '
                         'SELECT 16777216::INTEGER AS x FROM "m$KPIs"')
                for left, right in (((inner if operation == "UNION" else f"({inner})"),
                                     'SELECT 0::REAL AS x FROM "m$KPIs"'),
                                    ('SELECT 0::REAL AS x FROM "m$KPIs"', f"({inner})")):
                    compound = f"{left} {operation} {right}"
                    queries.extend([f'SELECT x FROM ({compound}) s ORDER BY x',
                                    f'SELECT COUNT(*) AS n FROM ({compound}) s'])
        for sql in queries:
            statement = await conn.prepare(sql)
            native = [list(row) for row in await statement.fetch()]
            meta, rows, error = evaluate_kpi_query(sql, columns, inputs)
            assert error is None, (sql, error)
            assert rows == native, (sql, rows, native)
            attributes = statement.get_attributes()
            kinds = [{16: "boolean", 20: "int8", 23: "int4", 700: "float4", 701: "float8", 1700: "numeric"}[
                attribute.type.oid
            ] for attribute in attributes]
            assert [column["name"] for column in meta] == [attribute.name for attribute in attributes], (sql, meta)
            assert [column.get("type", column.get("data_type")) for column in meta] == kinds, (sql, meta)
            inferred = infer_kpi_query_output_types(sql, columns)
            assert inferred is not None and [kind for _, kind in inferred] == kinds, (sql, inferred)

        for literal in ("1e-50", "-1e-50", "1e400", "-1e400"):
            sql = f'SELECT CAST({literal} AS REAL) AS x FROM "m$KPIs" LIMIT 1'
            with pytest.raises(asyncpg.PostgresError) as native_error:
                await conn.fetch(sql)
            assert native_error.value.sqlstate == "22003"
            _, rows, error = evaluate_kpi_query(sql, columns, inputs)
            assert rows == [] and error is not None and "real out of range" in error
    finally:
        await conn.close()
