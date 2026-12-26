"""G13 DR-002/005 known-result checks on run-like-ci's disposable PG15."""
from __future__ import annotations

import os
from datetime import datetime, time
from uuid import UUID

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from shared.typed_member_ref import JSON_NULL_MEMBER
from src.dax.xmla_server import _correlated_filter_sql, _topn_member_predicate, _where_literal

pytestmark = pytest.mark.suite_gate_required


@pytest.fixture
def disposable_pg_url():
    raw_url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not raw_url:
        pytest.skip("requires run-like-ci disposable PostgreSQL 15 fixture")
    url = make_url(raw_url)
    if url.host != "postgres" or url.database != "tessallite_system":
        pytest.skip("refusing non-run-like-ci database; only disposable PG15 is allowed")

    return url


@pytest.mark.asyncio
async def test_g13_dr002_dr005_postgres_known_rows_and_values(disposable_pg_url):
    url = disposable_pg_url
    # Use asyncpg's actual default JSON/JSONB codec, exactly like the routed
    # source executor (raw JSON document strings; SQL NULL is Python None).
    conn = await asyncpg.connect(
        host=url.host, port=url.port or 5432, database=url.database,
        user=url.username, password=url.password,
    )
    try:
        async with conn.transaction():
            version_num = int(await conn.fetchval("SHOW server_version_num"))
            assert version_num // 10000 == 15
            print(f"POSTGRES_SERVER_MAJOR={version_num // 10000} server_version_num={version_num}")
            # JSONB equality ignores numeric formatting, including nested values.
            from shared.typed_member_ref import decode_jsonb_source_value, encode_jsonb_member_key_token
            numeric_equal = await conn.fetchval(
                "SELECT '1'::jsonb = '1.0'::jsonb AND '0'::jsonb = '0.00'::jsonb "
                "AND jsonb_build_object('n', 1::numeric) = jsonb_build_object('n', 1.0::numeric)"
            )
            assert numeric_equal is True
            assert encode_jsonb_member_key_token(decode_jsonb_source_value("1")) == encode_jsonb_member_key_token(decode_jsonb_source_value("1.0"))
            assert encode_jsonb_member_key_token(decode_jsonb_source_value("0")) == encode_jsonb_member_key_token(decode_jsonb_source_value("0.00"))
            assert encode_jsonb_member_key_token(decode_jsonb_source_value('{"n":1}')) == encode_jsonb_member_key_token(decode_jsonb_source_value('{"n":1.0}'))
            print("DR003_JSONB_NUMERIC_IDENTITY equivalent=TRUE top_level=1/1.0,0/0.00 nested={n:1}/{n:1.0}")
            await conn.execute("""
                CREATE TEMP TABLE g13_dr_known (
                    payload JSONB, region JSONB, country_bool BOOLEAN,
                    country_int INTEGER, amount NUMERIC, distinct_id INTEGER
                ) ON COMMIT DROP
            """)
            await conn.execute("""
                INSERT INTO g13_dr_known VALUES
                  (NULL, NULL, NULL, NULL, 10, 1),
                  ('null'::jsonb, 'null'::jsonb, NULL, NULL, 20, 2),
                  ('true'::jsonb, 'true'::jsonb, TRUE, 1, 30, 3),
                  ('false'::jsonb, 'false'::jsonb, FALSE, 2, 40, 4),
                  ('1'::jsonb, '1'::jsonb, TRUE, 1, 50, 5),
                  ('0'::jsonb, '0'::jsonb, FALSE, 2, 60, 6),
                  ('"abc"'::jsonb, '"abc"'::jsonb, TRUE, 1, 70, 7),
                  ('{"x":1}'::jsonb, '{"x":1}'::jsonb, FALSE, 2, 80, 8),
                  ('[true]'::jsonb, '[true]'::jsonb, TRUE, 1, 90, 9)
            """)

            # Ordinary JSONB predicates: each supported JSON scalar/container
            # selects exactly its own source row; JSON null != SQL NULL.
            cases = [
                (True, 1), (False, 1), (1, 1), (0, 1), ("abc", 1),
                ({"x": 1}, 1), ([True], 1), (JSON_NULL_MEMBER, 1),
            ]
            for value, expected in cases:
                literal = _where_literal(value, "JSONB")
                count = await conn.fetchval(
                    f"SELECT count(*) FROM g13_dr_known WHERE payload = {literal}"
                )
                assert count == expected, (value, literal, count)
                print(f"DR005_ORDINARY value={value!r} rows={count}")
            sql_null = _correlated_filter_sql(
                {"any": [[("payload", None)]]},
                lambda n: f'"{n}"', {"payload": "JSONB"},
            )
            json_null = _correlated_filter_sql(
                {"any": [[("payload", JSON_NULL_MEMBER)]]},
                lambda n: f'"{n}"', {"payload": "JSONB"},
            )
            sql_null_count = await conn.fetchval(
                f"SELECT count(*) FROM g13_dr_known WHERE {sql_null}"
            )
            json_null_count = await conn.fetchval(
                f"SELECT count(*) FROM g13_dr_known WHERE {json_null}"
            )
            assert (sql_null_count, json_null_count) == (1, 1)
            print(f"DR005_NULLS sql_null_rows={sql_null_count} jsonb_json_null_rows={json_null_count}")
            correlated_null = _correlated_filter_sql(
                {"any": [[("country_bool", None)]]},
                lambda n: f'"{n}"', {"country_bool": "BOOLEAN"},
            )
            correlated_rows = await conn.fetchrow(
                f"SELECT count(*), sum(amount) FROM g13_dr_known WHERE {correlated_null}"
            )
            direct_rows = await conn.fetchrow(
                'SELECT count(*), sum(amount) FROM g13_dr_known WHERE "country_bool" IS NULL'
            )
            assert tuple(correlated_rows) == tuple(direct_rows) == (2, 30)
            print(f"DR004_CORRELATED_NULL rows={correlated_rows[0]} sum={correlated_rows[1]} direct_match=YES")

            # Top-N source rows arrive as raw asyncpg JSONB text. Verify decoding
            # preserves JSON null separately and constrains exactly both null rows.
            detail = await conn.fetch(
                "SELECT payload FROM g13_dr_known WHERE amount IN (10, 20) ORDER BY amount"
            )
            predicate = _topn_member_predicate(
                detail_rows=[dict(row) for row in detail],
                grain_dim_cols=["payload"], quote_fn=lambda n: f'"{n}"',
                dim_type_map={"payload": "JSONB"},
                decode_jsonb_driver_text=True,
            )
            topn = await conn.fetchrow(
                f"SELECT count(*), sum(amount) FROM g13_dr_known WHERE {predicate}"
            )
            assert tuple(topn) == (2, 30)
            print(f"DR005_TOPN survivor_rows={topn[0]} amount_sum={topn[1]}")

            # DR-002 known result: typed JSONB/SQL NULL member sets retain both
            # intended rows for AVG and COUNT DISTINCT, with exact source values.
            from src.dax.mdx_calc_members import DenomReQuerySpec, build_denominator_requery_sql

            spec = DenomReQuerySpec(
                calc_name="G13Known", measure_name="amount", agg="avg",
                model_slug="g13_dr_known", partition_key=("all",),
                member_dim="region", member_values=[JSON_NULL_MEMBER, None],
                dim_types={"region": "JSONB"},
            )
            avg_value = await conn.fetchval(build_denominator_requery_sql(spec))
            assert avg_value == 15
            print(f"DR002_AVG null_and_json_null_member_set={avg_value}")
            distinct_spec = DenomReQuerySpec(
                calc_name="G13Known", measure_name="distinct_id", agg="count_distinct",
                model_slug="g13_dr_known", partition_key=("all",),
                member_dim="region", member_values=[JSON_NULL_MEMBER, None],
                dim_types={"region": "JSONB"},
            )
            distinct_value = await conn.fetchval(
                build_denominator_requery_sql(distinct_spec)
            )
            assert distinct_value == 2
            print(f"DR002_COUNT_DISTINCT null_and_json_null_member_set={distinct_value}")

            # DR-001 actual partition values: SQL NULL, Boolean TRUE, integer 1.
            null_partition = DenomReQuerySpec(
                calc_name="G13Null", measure_name="amount", agg="avg",
                model_slug="g13_dr_known", partition_key=("(blank)",),
                partition_dims=["country_bool"], partition_values=["(blank)"],
                partition_raw_values=[None],
                blank_sources={"country_bool": frozenset({"null_only"})},
                dim_types={"country_bool": "BOOLEAN"},
            )
            bool_partition = DenomReQuerySpec(
                calc_name="G13Bool", measure_name="amount", agg="avg",
                model_slug="g13_dr_known", partition_key=("True",),
                partition_dims=["country_bool"], partition_values=["True"],
                partition_raw_values=[True],
                dim_types={"country_bool": "BOOLEAN"},
            )
            int_partition = DenomReQuerySpec(
                calc_name="G13Int", measure_name="amount", agg="avg",
                model_slug="g13_dr_known", partition_key=("1",),
                partition_dims=["country_int"], partition_values=["1"],
                partition_raw_values=[1],
                dim_types={"country_int": "INTEGER"},
            )
            partition_values = [
                await conn.fetchval(build_denominator_requery_sql(item))
                for item in (null_partition, bool_partition, int_partition)
            ]
            assert partition_values == [15, 60, 60]
            print(f"DR001_PARTITION_AVG sql_null={partition_values[0]} boolean_true={partition_values[1]} integer_one={partition_values[2]}")
    finally:
        await conn.close()


@pytest.mark.parametrize("calc_type", ["pct_parent", "pct_row_total", "pct_col_total", "pct_axis_total"])
@pytest.mark.parametrize("agg", ["avg", "count_distinct"])
@pytest.mark.asyncio
async def test_typed_partition_percentages_match_native_postgres(disposable_pg_url, calc_type, agg):
    """Bug-12454: planner -> real predicate execution -> evaluator, vs PG totals.

    Keys with identical captions remain distinct; the raw predicate selects
    exactly its JSONB type. SQL NULL and JSON null remain separate partitions.
    """
    from src.dax.mdx_calc_members import (
        CalcMember, build_denominator_requery_sql, evaluate_calc_members,
        plan_denominator_requeried,
    )
    from src.dax.mdx_execute import normalize_declared_member_rows

    url = disposable_pg_url
    conn = await asyncpg.connect(host=url.host, port=url.port or 5432,
        database=url.database, user=url.username, password=url.password)
    try:
        async with conn.transaction():
            await conn.execute('CREATE TEMP TABLE partition_percentages '
                '(region jsonb, child text, amount numeric) ON COMMIT DROP')
            keys = ['1', '"1"', 'true', '"True"', 'null', None,
                    '{"x":1}', '"{\'x\': 1}"', '[1]', '"[1]"', '"east"',
                    '""', '"(blank)"']
            for index, key in enumerate(keys):
                await conn.executemany('INSERT INTO partition_percentages VALUES ($1::jsonb, $2, $3)', [
                    (key, 'A', index + 1), (key, 'A', index + 1),
                    (key, 'B', index + 1),
                    (key, 'B', (index + 1) * (4 if index % 2 else 1)),
                ])
            aggregate = 'AVG(amount)' if agg == 'avg' else 'COUNT(DISTINCT amount)'
            leaf_sql = f'SELECT region, child, {aggregate} AS amount FROM partition_percentages GROUP BY region, child'
            native = await conn.fetch(f'WITH leaves AS ({leaf_sql}), totals AS ('
                f'SELECT region, {aggregate} AS denominator FROM partition_percentages GROUP BY region) '
                'SELECT l.region, l.child, l.amount, t.denominator, '
                'l.amount::numeric / t.denominator AS ratio FROM leaves l JOIN totals t '
                'ON l.region IS NOT DISTINCT FROM t.region ORDER BY l.region, l.child')
            rows = normalize_declared_member_rows(['region', 'child', 'amount'],
                [{name: row[name] for name in ('region', 'child', 'amount')} for row in native],
                [{"name": "region", "data_type": "JSONB"}])
            calc = CalcMember(name='Percentage', expression='x', calc_type=calc_type,
                base_measure='amount', ref_member_parts=['child', 'child'],
                axis_total_axis=0, axis_total_denom_dims=['child'])
            meta = [{"name": "amount", "default_agg": agg}]
            axes = ({"row_axis_dims": ['child'], "col_axis_dims": ['region']}
                    if calc_type == 'pct_col_total' else
                    {"row_axis_dims": ['region'], "col_axis_dims": ['child']})
            specs = plan_denominator_requeried([calc], meta, 'partition_percentages',
                ['region', 'child'], rows, **axes)
            assert len(specs) == len(keys)
            denominators = {}
            for spec in specs:
                spec.dim_types = {"region": "JSONB"}
                assert len(spec.partition_raw_values) == 1
                denominators[(spec.calc_name, spec.partition_key)] = await conn.fetchval(
                    build_denominator_requery_sql(spec))
            evaluate_calc_members([calc], rows, ['amount'], ['region', 'child'],
                measures_meta=meta, denom_requery_results=denominators, **axes)
            for row, expected in zip(rows, native):
                assert row['Percentage'] == pytest.approx(float(expected['ratio']))
            print(f'Bug-12454 {agg} {calc_type}: {len(specs)} typed partitions, '
                  f'{len(rows)} ratios match native PostgreSQL')
    finally:
        await conn.close()


@pytest.mark.parametrize("value,column_type", [
    (UUID("12345678-1234-5678-9012-123456789abc"), "UUID"),
    (datetime.fromisoformat("2026-10-26T12:34:56.123456+01:30"), "TIMESTAMPTZ"),
    (time(12, 34, 56, 123456), "TIME"),
    (time.fromisoformat("12:34:56.123456+01:30"), "TIME WITH TIME ZONE"),
])
@pytest.mark.asyncio
async def test_native_scalar_member_predicates_preserve_exact_values(value, column_type, disposable_pg_url):
    from src.dax.member_uname import escape_member_key, unescape_member_key
    import sqlglot
    from sqlglot import exp

    decoded = unescape_member_key(escape_member_key(value))
    literal = sqlglot.parse_one(_where_literal(decoded, column_type), read="postgres")
    assert isinstance(literal, exp.Literal) and literal.is_string
    assert literal.this == (value.isoformat() if isinstance(value, (time, datetime)) else str(value))
    url = disposable_pg_url
    connection = await asyncpg.connect(
        host=url.host, port=url.port or 5432, database=url.database,
        user=url.username, password=url.password,
    )
    try:
        selected = await connection.fetchval(
            f"SELECT ({_where_literal(decoded, column_type)})::{column_type} = $1::{column_type}", value,
        )
        assert selected is True
        if column_type == "TIMESTAMPTZ":
            from shared.typed_member_ref import decode_member_source_value
            native = await connection.fetchval("SELECT $1::TIMESTAMPTZ", value)
            restored = decode_member_source_value(native.isoformat(), column_type)
            assert type(restored) is datetime and restored == native
            assert escape_member_key(restored) == escape_member_key(native)
    finally:
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("percentage", [False, True])
@pytest.mark.parametrize("calculated_operand", [False, True])
async def test_difference_execute_keeps_jsonb_reference_partitions(
    disposable_pg_url, monkeypatch, percentage, calculated_operand,
):
    """Actual XMLA cells use reference predicates executed by PostgreSQL."""
    import asyncio
    import sqlglot
    from sqlglot import exp
    from src.dax import xmla_server
    from src.dax.member_uname import canonical_member_uname
    from shared.typed_member_ref import decode_jsonb_source_value
    from modely_excel_support import execute, install_modely, parse_dataset

    url = disposable_pg_url
    conn = await asyncpg.connect(host=url.host, port=url.port or 5432,
        database=url.database, user=url.username, password=url.password)
    try:
        async with conn.transaction():
            await conn.execute('CREATE TEMP TABLE modely (region jsonb, child text, "Amount" numeric) ON COMMIT DROP')
            keys = ['1', '"1"', '{"n":1}', '{"n":"1"}', '[1]', '["1"]', 'true', 'null', None]
            expected = {}
            for n, key in enumerate(keys, 1):
                await conn.executemany('INSERT INTO modely VALUES ($1::jsonb, $2, $3)',
                                      [(key, 'A', n), (key, 'B', n * n + 10), (key, 'C', n * 3)])
                uname = canonical_member_uname('[Dimensions].[region]', 'region',
                    [decode_jsonb_source_value(key)], is_multi_level=False)
                denominator = n - n * 3 if calculated_operand else n
                expected[uname] = (n * n + 10 - n) / (denominator if percentage else 1)
            calls = []
            connection_lock = asyncio.Lock()

            async def query(**kwargs):
                calls.append(kwargs['sql'])
                # The fixture stands in for the semantic binder: a bare model
                # measure at GROUP BY () means its declared SUM aggregation.
                # All planner-produced predicates still execute on real PG.
                tree = sqlglot.parse_one(kwargs['sql'], read='postgres')
                group = tree.args.get('group')
                if group is not None and 'GROUP BY ()' in kwargs['sql']:
                    tree.set('group', None)
                    for item in list(tree.expressions):
                        column = item.this if isinstance(item, exp.Alias) else item
                        if isinstance(column, exp.Column) and column.name == 'Amount':
                            item.replace(exp.alias_(exp.Sum(this=column.copy()), item.alias_or_name, quoted=True))
                async with connection_lock:
                    records = await conn.fetch(tree.sql(dialect='postgres'))
                columns = list(records[0].keys()) if records else []
                return {'columns': columns, 'rows': [dict(row) for row in records],
                        'executed_deployed_version_id': 'v1', 'executed_deploy_epoch': 1,
                        'truncated': False}

            install_modely(monkeypatch, query,
                dimensions=[{'name': 'region', 'data_type': 'JSONB'}, {'name': 'child', 'data_type': 'TEXT'}],
                measures=[{'name': 'Amount', 'default_agg': 'sum'}])

            async def no_hierarchies(*args, **kwargs):
                return []

            monkeypatch.setattr(xmla_server, 'get_model_hierarchies', no_hierarchies)

            operand = 'Inner' if calculated_operand else 'Amount'
            inner = ('MEMBER [Measures].[Inner] AS '
                     '([Measures].[Amount] - ([Measures].[Amount], [child].[child].&[C])) '
                     if calculated_operand else '')
            numerator = f'([Measures].[{operand}] - ([Measures].[{operand}], [child].[child].&[A]))'
            expression = numerator + (f' / ([Measures].[{operand}], [child].[child].&[A])' if percentage else '')
            result = parse_dataset(await execute(
                f'WITH {inner}MEMBER [Measures].[Delta] AS {expression} '
                'SELECT {[Measures].[Delta]} ON 0, '
                '([region].[region].Members * {[child].[child].&[B]}) ON 1 FROM [modely]',
            ))
            assert result.fault is None, (result.fault, calls)
            assert len(result.axes['Axis1']) == len(keys)
            for index, position in enumerate(result.axes['Axis1']):
                assert float(result.cells[index]) == pytest.approx(expected[position[0]['UName']])
            assert len(calls) >= len(keys) + 1
    finally:
        await conn.close()
