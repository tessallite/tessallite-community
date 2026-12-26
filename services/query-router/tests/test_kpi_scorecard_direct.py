"""Restored direct $KPIs scorecard statement guards."""
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from test_kpi_table_query import (
    _ScalarsResult, _StatefulDB, _deploy_row, _deployed_shape, _fake_model,
    _kpi_def, _kpi_latest, _patch_authority, _patch_observation,
)


async def _direct_scorecard_rows(monkeypatch, sql, latest_rows, input_dialect="postgres"):
    from src.api.routes import _handle_kpi_table_query
    from src.parsing.sql_parser import parse_sql_to_ir

    _patch_observation(monkeypatch)
    model_id = str(uuid.uuid4())
    _patch_authority(monkeypatch, _deployed_shape(kpi_rows=[_deploy_row(r) for r in latest_rows]))
    db = _StatefulDB([
        _ScalarsResult([], scalar=_fake_model(model_id)),
        _ScalarsResult([(r, _kpi_def()) for r in latest_rows]),
    ])
    return await _handle_kpi_table_query(
        db, model_id, parse_sql_to_ir(sql, model_id, input_dialect=input_dialect),
        user_identity="u@t.com", tenant_id="acme",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,input_dialect,expected_columns,expected_rows", [
    (
        'SELECT kpi_name, value FROM "modelx$KPIs" WHERE kpi_name = \'Fee Income\' LIMIT 1', "postgres",
        ["kpi_name", "value"], [{"kpi_name": "Fee Income", "value": 12.5}],
    ),
    (
        'SELECT kpi_name, value FROM "modelx$KPIs" WHERE value IS NULL', "postgres",
        ["kpi_name", "value"], [{"kpi_name": "Unavailable", "value": None}],
    ),
    (
        'SELECT kpi_name FROM "modelx$KPIs" ORDER BY value DESC NULLS LAST LIMIT 1', "postgres",
        ["kpi_name"], [{"kpi_name": "Fee Income"}],
    ),
    (
        "SELECT TOP 1 [kpi_name], [value] FROM [modelx$KPIs] WHERE [value] > 10", "tsql",
        ["kpi_name", "value"], [{"kpi_name": "Fee Income", "value": 12.5}],
    ),
])
async def test_direct_scorecard_statement_applies_projection_filter_and_order_before_limit(
    monkeypatch, sql, input_dialect, expected_columns, expected_rows,
):
    from src.api.routes import _handle_kpi_table_query
    from src.parsing.sql_parser import parse_sql_to_ir

    _patch_observation(monkeypatch)
    model_id = str(uuid.uuid4())
    first = _kpi_latest("Unavailable")
    first.value = None
    second = _kpi_latest("Fee Income", 12.5)
    _patch_authority(monkeypatch, _deployed_shape(kpi_rows=[_deploy_row(first), _deploy_row(second)]))
    db = _StatefulDB([
        _ScalarsResult([], scalar=_fake_model(model_id)),
        _ScalarsResult([(first, _kpi_def()), (second, _kpi_def())]),
    ])
    response = await _handle_kpi_table_query(
        db, model_id, parse_sql_to_ir(sql, model_id, input_dialect=input_dialect),
        user_identity="u@t.com", tenant_id="acme",
    )
    assert response.columns == expected_columns
    assert response.rows == expected_rows
    assert response.rows_returned == len(expected_rows)


@pytest.mark.asyncio
async def test_direct_scorecard_unsupported_statement_refuses_the_full_rowset(monkeypatch):
    from fastapi import HTTPException
    from src.api.routes import _handle_kpi_table_query
    from src.parsing.sql_parser import parse_sql_to_ir

    _patch_observation(monkeypatch)
    model_id = str(uuid.uuid4())
    row = _kpi_latest("Fee Income", 12.5)
    _patch_authority(monkeypatch, _deployed_shape(kpi_rows=[_deploy_row(row)]))
    db = _StatefulDB([
        _ScalarsResult([], scalar=_fake_model(model_id)), _ScalarsResult([(row, _kpi_def())]),
    ])
    with pytest.raises(HTTPException) as error:
        await _handle_kpi_table_query(db, model_id, parse_sql_to_ir(
            'SELECT * FROM "modelx$KPIs" WHERE unavailable_function(kpi_name) = 1', model_id,
        ))
    assert error.value.status_code == 422
    assert "$KPIs" in str(error.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,expected_names", [
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE value > \'10\' ORDER BY kpi_name', ["High"]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE value < \'10\' ORDER BY kpi_name', ["Low"]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE value = \'20\' ORDER BY kpi_name', ["High"]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE value = \'05.0\' ORDER BY kpi_name', ["Low"]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE value BETWEEN \'4\' AND \'10\' ORDER BY kpi_name', ["Low"]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE target > \'12\' AND trend_pct < \'0\' ORDER BY kpi_name', ["High"]),
])
async def test_direct_scorecard_quoted_numeric_comparisons_follow_postgres(
    monkeypatch, sql, expected_names,
):
    from src.api.routes import _handle_kpi_table_query
    from src.parsing.sql_parser import parse_sql_to_ir

    _patch_observation(monkeypatch)
    model_id = str(uuid.uuid4())
    low = _kpi_latest("Low", 5.0)
    low.target = 10.0
    low.trend_pct = 0.05
    high = _kpi_latest("High", 20.0)
    high.target = 15.0
    high.trend_pct = -0.10
    _patch_authority(monkeypatch, _deployed_shape(kpi_rows=[_deploy_row(low), _deploy_row(high)]))
    db = _StatefulDB([
        _ScalarsResult([], scalar=_fake_model(model_id)),
        _ScalarsResult([(low, _kpi_def()), (high, _kpi_def())]),
    ])
    response = await _handle_kpi_table_query(
        db, model_id, parse_sql_to_ir(sql, model_id),
        user_identity="u@t.com", tenant_id="acme",
    )
    assert [r["kpi_name"] for r in response.rows] == expected_names


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    'SELECT kpi_name FROM "modelx$KPIs" WHERE value > \'abc\'',
    'SELECT kpi_name FROM "modelx$KPIs" WHERE status = \'1.5\'',
    'SELECT kpi_name FROM "modelx$KPIs" WHERE kpi_name > 10',
    'SELECT CAST(kpi_name AS NUMERIC) FROM "modelx$KPIs"',
    'SELECT kpi_name FROM "modelx$KPIs" WHERE value LIKE \'12%\'',
    'SELECT kpi_name FROM "modelx$KPIs" WHERE status = TRUE',
    'SELECT status + TRUE FROM "modelx$KPIs"',
    'SELECT NULLIF(status, TRUE) FROM "modelx$KPIs"',
    'SELECT COALESCE(status, TRUE) FROM "modelx$KPIs"',
    'SELECT status FROM "modelx$KPIs" WHERE status',
    'SELECT CASE WHEN status = 1 THEN status ELSE status_label END FROM "modelx$KPIs"',
    """SELECT status FROM "modelx$KPIs" WHERE CAST(status AS BIGINT) LIKE '1%'""",
    'SELECT LOWER(status) FROM "modelx$KPIs"',
    'SELECT LENGTH(status) FROM "modelx$KPIs"',
    'SELECT CAST(40000 AS SMALLINT) FROM "modelx$KPIs"',
    "SELECT CASE WHEN status = 1 THEN status ELSE 'not_an_integer' END FROM \"modelx$KPIs\"",
    'SELECT CASE t.value WHEN 0.1 THEN 1 ELSE 0 END '
    'FROM (SELECT kpi_name AS value FROM "modelx$KPIs") t',
    'SELECT CASE 0.1 WHEN t.value THEN 1 ELSE 0 END '
    'FROM (SELECT kpi_name AS value FROM "modelx$KPIs") t',
])
async def test_direct_scorecard_refuses_incompatible_type_comparisons(monkeypatch, sql):
    from fastapi import HTTPException
    from src.api.routes import _handle_kpi_table_query
    from src.parsing.sql_parser import parse_sql_to_ir

    _patch_observation(monkeypatch)
    model_id = str(uuid.uuid4())
    row = _kpi_latest("Fee Income", 12.5)
    _patch_authority(monkeypatch, _deployed_shape(kpi_rows=[_deploy_row(row)]))
    db = _StatefulDB([
        _ScalarsResult([], scalar=_fake_model(model_id)), _ScalarsResult([(row, _kpi_def())]),
    ])
    with pytest.raises(HTTPException) as error:
        await _handle_kpi_table_query(db, model_id, parse_sql_to_ir(sql, model_id))
    assert error.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,expected_names", [
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE kpi_name LIKE \'fee%\' ORDER BY kpi_name', ["fee refund"]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE kpi_name LIKE \'Fee%\' ORDER BY kpi_name', ["Fee Income"]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE kpi_name ILIKE \'fee%\' ORDER BY kpi_name', ["Fee Income", "fee refund"]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE kpi_name NOT ILIKE \'fee%\' ORDER BY kpi_name', ["Margin"]),
])
async def test_direct_scorecard_like_is_case_sensitive_and_ilike_is_case_insensitive(
    monkeypatch, sql, expected_names,
):
    from src.api.routes import _handle_kpi_table_query
    from src.parsing.sql_parser import parse_sql_to_ir

    _patch_observation(monkeypatch)
    model_id = str(uuid.uuid4())
    rows = [
        _kpi_latest("Fee Income", 12.5),
        _kpi_latest("fee refund", 3.0),
        _kpi_latest("Margin", 0.42),
    ]
    _patch_authority(monkeypatch, _deployed_shape(kpi_rows=[_deploy_row(r) for r in rows]))
    db = _StatefulDB([
        _ScalarsResult([], scalar=_fake_model(model_id)),
        _ScalarsResult([(r, _kpi_def()) for r in rows]),
    ])
    response = await _handle_kpi_table_query(
        db, model_id, parse_sql_to_ir(sql, model_id),
        user_identity="u@t.com", tenant_id="acme",
    )
    assert [r["kpi_name"] for r in response.rows] == expected_names


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,expected_names", [
    ('SELECT "modelx$KPIs".kpi_name FROM "modelx$KPIs" '
     'WHERE "modelx$KPIs".value > 10 ORDER BY "modelx$KPIs".kpi_name', ["High"]),
    # High was evaluated at 08:30 UTC, after 09:00+01:00 (08:00 UTC).
    ("SELECT kpi_name FROM \"modelx$KPIs\" WHERE evaluated_at < '2026-10-16T09:00:00+01:00'", ["Low"]),
    ("SELECT kpi_name FROM \"modelx$KPIs\" WHERE evaluated_at > '2026-10-16T09:00:00+01:00'", ["High"]),
])
async def test_direct_scorecard_qualified_columns_and_timestamp_instants(
    monkeypatch, sql, expected_names,
):
    from src.api.routes import _handle_kpi_table_query
    from src.parsing.sql_parser import parse_sql_to_ir

    _patch_observation(monkeypatch)
    model_id = str(uuid.uuid4())
    low = _kpi_latest("Low", 5.0)
    low.evaluated_at = datetime(2026, 10, 16, 7, 30, tzinfo=timezone.utc)
    high = _kpi_latest("High", 20.0)
    high.evaluated_at = datetime(2026, 10, 16, 8, 30, tzinfo=timezone.utc)
    _patch_authority(monkeypatch, _deployed_shape(kpi_rows=[_deploy_row(low), _deploy_row(high)]))
    db = _StatefulDB([
        _ScalarsResult([], scalar=_fake_model(model_id)),
        _ScalarsResult([(low, _kpi_def()), (high, _kpi_def())]),
    ])
    response = await _handle_kpi_table_query(
        db, model_id, parse_sql_to_ir(sql, model_id),
        user_identity="u@t.com", tenant_id="acme",
    )
    assert [r["kpi_name"] for r in response.rows] == expected_names


@pytest.mark.asyncio
async def test_direct_scorecard_refuses_a_cte_named_like_the_private_rowset(monkeypatch):
    from fastapi import HTTPException
    from src.api.routes import _handle_kpi_table_query
    from src.parsing.sql_parser import parse_sql_to_ir

    _patch_observation(monkeypatch)
    model_id = str(uuid.uuid4())
    row = _kpi_latest("Fee Income", 12.5)
    _patch_authority(monkeypatch, _deployed_shape(kpi_rows=[_deploy_row(row)]))
    db = _StatefulDB([
        _ScalarsResult([], scalar=_fake_model(model_id)), _ScalarsResult([(row, _kpi_def())]),
    ])
    sql = (
        "WITH kpis AS (SELECT 'Fake' AS kpi_name, 999999.99 AS value) "
        'SELECT kpi_name, value FROM "modelx$KPIs"'
    )
    with pytest.raises(HTTPException) as error:
        await _handle_kpi_table_query(db, model_id, parse_sql_to_ir(sql, model_id))
    assert error.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect,function,table", [("bigquery", "IF", "`modelx$KPIs`"),
                                                    ("tsql", "IIF", "[modelx$KPIs]")])
async def test_direct_scorecard_conditionals_keep_the_authored_dialect_and_exact_wire_values(monkeypatch, dialect, function, table):
    sql = f"SELECT SUM({function}(value > 0, value, 0)) AS s FROM {table}"
    response = await _direct_scorecard_rows(
        monkeypatch, sql, [_kpi_latest("a", D("0.1")), _kpi_latest("b", D("0.2"))], input_dialect=dialect,
    )
    assert response.rows == [{"s": D("0.3")}]
    assert isinstance(response.rows[0]["s"], D)
    assert json.loads(response.model_dump_json())["rows"] == [{"s": "0.3"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,expected_rows", [
    # Bug-11652: 0.1 + 0.2 is 0.3, not 0.30000000000000004.
    ('SELECT value + target AS s FROM "modelx$KPIs" WHERE kpi_name = \'Small\'', [{"s": D("0.3")}]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE value + target = 0.3', [{"kpi_name": "Small"}]),
    ('SELECT SUM(value) AS s FROM "modelx$KPIs" WHERE value < 1', [{"s": D("0.1")}]),
    # 2^53 and 2^53 + 1 stay distinct and exact.
    ('SELECT COUNT(DISTINCT value) AS n FROM "modelx$KPIs" WHERE value > 1', [{"n": 2}]),
    ('SELECT MAX(value) AS m FROM "modelx$KPIs"', [{"m": D("9007199254740993")}]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE value = 9007199254740993', [{"kpi_name": "Odd"}]),
    ('SELECT kpi_name FROM "modelx$KPIs" ORDER BY value DESC LIMIT 1', [{"kpi_name": "Odd"}]),
    # A BI tool's wrapping derived table keeps the same exact values.
    ('SELECT t.v FROM (SELECT kpi_name, value + target AS v FROM "modelx$KPIs") t WHERE t.v = 0.3',
     [{"v": D("0.3")}]),
    ('SELECT * FROM (SELECT kpi_name, value FROM "modelx$KPIs") t WHERE t.value > 1 ORDER BY t.value DESC',
     [{"kpi_name": "Odd", "value": D("9007199254740993")},
      {"kpi_name": "Even", "value": D("9007199254740992")}]),
    ('SELECT CASE t.kpi_name WHEN 0.1 THEN 1 ELSE 0 END AS s '
     'FROM (SELECT value AS kpi_name FROM "modelx$KPIs") t ORDER BY t.kpi_name',
     [{"s": 1}, {"s": 0}, {"s": 0}]),
])
async def test_direct_scorecard_numeric_values_stay_exact(monkeypatch, sql, expected_rows):
    small = _kpi_latest("Small", D("0.1"))
    small.target = D("0.2")
    even = _kpi_latest("Even", D("9007199254740992"))
    odd = _kpi_latest("Odd", D("9007199254740993"))
    response = await _direct_scorecard_rows(monkeypatch, sql, [small, even, odd])
    assert response.rows == expected_rows
    assert all(type(v) is type(e) for r, x in zip(response.rows, expected_rows)
               for v, e in zip(r.values(), x.values()))
    # Bug-11720: decimals reach the gateway as exact text, as every /execute
    # result carries them, so its own statement evaluation starts exact.
    wire = json.loads(response.model_dump_json())["rows"]
    assert wire == [{k: str(v) if isinstance(v, D) else v for k, v in r.items()}
                    for r in expected_rows]


@pytest.mark.asyncio
@pytest.mark.parametrize("sql,expected_rows", [
    # Bug-11653: 09:00+01:00 is 08:00 UTC, earlier than 08:30 UTC.
    ('SELECT kpi_name FROM "modelx$KPIs" ORDER BY evaluated_at DESC LIMIT 1', [{"kpi_name": "Latest"}]),
    ('SELECT kpi_name FROM "modelx$KPIs" ORDER BY evaluated_at, kpi_name',
     [{"kpi_name": "Azores"}, {"kpi_name": "London"}, {"kpi_name": "Latest"}]),
    ('SELECT COUNT(DISTINCT evaluated_at) AS n FROM "modelx$KPIs"', [{"n": 2}]),
    ('SELECT kpi_name FROM "modelx$KPIs" WHERE evaluated_at = (SELECT MAX(evaluated_at) FROM "modelx$KPIs")',
     [{"kpi_name": "Latest"}]),
    # Bug-11656: date and timestamp casts of literals evaluate as instants.
    ("SELECT kpi_name FROM \"modelx$KPIs\" WHERE evaluated_at > CAST('2026-10-16 08:15:00' AS TIMESTAMP)",
     [{"kpi_name": "Latest"}]),
    ("SELECT kpi_name FROM \"modelx$KPIs\" WHERE evaluated_at >= TIMESTAMPTZ '2026-10-16T09:30:00+01:00'",
     [{"kpi_name": "Latest"}]),
    ("SELECT COUNT(*) AS n FROM \"modelx$KPIs\" WHERE evaluated_at >= CAST('2026-10-16' AS DATE)", [{"n": 3}]),
    ("SELECT COUNT(*) AS n FROM \"modelx$KPIs\" WHERE CAST(evaluated_at AS TIMESTAMP) < '2026-10-16T08:30:00Z'",
     [{"n": 2}]),
])
async def test_direct_scorecard_evaluated_at_orders_and_casts_as_instants(
    monkeypatch, sql, expected_rows,
):
    from datetime import timedelta

    latest = _kpi_latest("Latest", 1.0)
    latest.evaluated_at = datetime(2026, 10, 16, 8, 30, tzinfo=timezone.utc)
    london = _kpi_latest("London", 2.0)
    london.evaluated_at = datetime(2026, 10, 16, 9, 0, tzinfo=timezone(timedelta(hours=1)))
    azores = _kpi_latest("Azores", 3.0)
    azores.evaluated_at = datetime(2026, 10, 16, 7, 0, tzinfo=timezone(timedelta(hours=-1)))
    response = await _direct_scorecard_rows(monkeypatch, sql, [latest, london, azores])
    assert response.rows == expected_rows


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "SELECT kpi_name FROM \"modelx$KPIs\" WHERE evaluated_at > CAST('not a time' AS TIMESTAMP)",
    "SELECT kpi_name FROM \"modelx$KPIs\" WHERE CAST(kpi_name AS TIMESTAMP) > '2026-01-01'",
    "SELECT kpi_name FROM \"modelx$KPIs\" WHERE CAST(value AS DATE) > '2026-01-01'",
])
async def test_direct_scorecard_refuses_other_date_and_timestamp_casts(monkeypatch, sql):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        await _direct_scorecard_rows(monkeypatch, sql, [_kpi_latest("Fee Income", 12.5)])
    assert error.value.status_code == 422


@pytest.mark.asyncio
async def test_scorecard_rest_allows_text_cast_for_like_and_lower(monkeypatch):
    response = await _direct_scorecard_rows(
        monkeypatch,
        'SELECT LOWER(CAST(status AS TEXT)) AS s FROM "modelx$KPIs" '
        """WHERE CAST(status AS TEXT) LIKE '1%'""",
        [_kpi_latest("Fee Income", 12.5)],
    )
    assert response.rows == [{"s": "1"}]


@pytest.mark.asyncio
async def test_scorecard_rest_returns_smallint_boundary_cast(monkeypatch):
    row = _kpi_latest("Fee Income", 12.5)
    row.status = -32768
    response = await _direct_scorecard_rows(
        monkeypatch,
        'SELECT CAST(status AS SMALLINT) AS n FROM "modelx$KPIs"',
        [row],
    )
    assert response.rows == [{"n": -32768}]


@pytest.mark.asyncio
async def test_scorecard_rest_returns_float4_rounded_cast_value(monkeypatch):
    response = await _direct_scorecard_rows(
        monkeypatch,
        'SELECT CAST(16777217 AS REAL) AS n FROM "modelx$KPIs" LIMIT 1',
        [_kpi_latest("Fee Income", 12.5)],
    )
    assert response.rows == [{"n": 16777216.0}]


@pytest.mark.asyncio
async def test_scorecard_rest_returns_bigint_value_and_count(monkeypatch):
    response = await _direct_scorecard_rows(
        monkeypatch,
        'SELECT CAST(\'3000000000\' AS BIGINT) AS n FROM "modelx$KPIs" LIMIT 1',
        [_kpi_latest("Fee Income", 12.5)],
    )
    assert response.rows == [{"n": 3000000000}]
    count_response = await _direct_scorecard_rows(
        monkeypatch, 'SELECT COUNT(*) AS n FROM "modelx$KPIs"',
        [_kpi_latest("Fee Income", 12.5)],
    )
    assert count_response.rows == [{"n": 1}]


@pytest.mark.asyncio
async def test_scorecard_rest_coerces_case_integer_literal(monkeypatch):
    row = _kpi_latest("Fee Income", 12.5)
    row.status = 2
    response = await _direct_scorecard_rows(
        monkeypatch,
        "SELECT CASE WHEN status = 1 THEN status ELSE '3' END AS result FROM \"modelx$KPIs\"",
        [row],
    )
    assert response.rows == [{"result": 3}]
