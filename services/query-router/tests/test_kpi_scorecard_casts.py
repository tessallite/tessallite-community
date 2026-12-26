"""Restored KPI scorecard cast, text, and boolean guards."""
import json
from decimal import Decimal as D

import pytest


def test_scorecard_boolean_and_case_types_are_checked_before_sqlite():
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    columns = [
        {"name": "status", "data_type": "int4"},
        {"name": "status_label", "data_type": "text"},
    ]
    rows = [[1, "one"], [2, "two"], [None, None]]
    for sql in (
        'SELECT status FROM "m$KPIs" WHERE status = TRUE',
        'SELECT CASE WHEN status = 1 THEN status ELSE status_label END FROM "m$KPIs"',
    ):
        _, result, error = evaluate_kpi_query(sql, columns, rows)
        assert result == [] and error is not None

    _, result, error = evaluate_kpi_query(
        'SELECT status FROM "m$KPIs" WHERE TRUE ORDER BY status', columns, rows,
    )
    assert error is None and result == [[1], [2], [None]]
    _, result, error = evaluate_kpi_query(
        'SELECT CASE WHEN status = 1 THEN status ELSE status + 1 END FROM "m$KPIs" ORDER BY status',
        columns, rows,
    )
    assert error is None and result == [[1], [3], [None]]
    _, result, error = evaluate_kpi_query(
        'SELECT CASE WHEN status = 1 THEN status ELSE NULL END FROM "m$KPIs" ORDER BY status',
        columns, rows,
    )
    assert error is None and result == [[1], [None], [None]]


@pytest.mark.parametrize("sql,expected,kind", [
    ('SELECT CAST(-32768 AS SMALLINT) AS x FROM "m$KPIs" LIMIT 1', -32768, "int2"),
    ('SELECT CAST(32767 AS SMALLINT) AS x FROM "m$KPIs" LIMIT 1', 32767, "int2"),
    ('SELECT CAST(16777217 AS REAL) AS x FROM "m$KPIs" LIMIT 1', 16777216.0, "float4"),
])
def test_scorecard_narrow_casts_keep_postgres_bounds_and_types(sql, expected, kind):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    columns, rows, error = evaluate_kpi_query(
        sql, [{"name": "status", "data_type": "int4"}], [[1]],
    )
    assert error is None and rows == [[expected]]
    assert columns == [{"name": "x", "type": kind}]


@pytest.mark.parametrize("sql", [
    'SELECT CAST(32768 AS SMALLINT) FROM "m$KPIs"',
    'SELECT CAST(-32769 AS SMALLINT) FROM "m$KPIs"',
    'SELECT CAST(2147483648 AS INTEGER) FROM "m$KPIs"',
    'SELECT CAST(40000 AS SMALLINT) FROM "m$KPIs"',
    'SELECT CAST(9223372036854775808 AS BIGINT) FROM "m$KPIs"',
])
def test_scorecard_narrow_integer_cast_overflow_is_refused(sql):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    _, rows, error = evaluate_kpi_query(
        sql, [{"name": "status", "data_type": "int4"}], [[1]],
    )
    assert rows == [] and error is not None


@pytest.mark.parametrize("sql", [
    """SELECT status FROM "m$KPIs" WHERE CAST(status AS BIGINT) LIKE '1%'""",
    """SELECT status FROM "m$KPIs" WHERE TRUE LIKE 't%'""",
    'SELECT LENGTH(status) FROM "m$KPIs"',
    'SELECT LOWER(status) FROM "m$KPIs"',
    'SELECT LOWER(TRUE) FROM "m$KPIs"',
    'SELECT LENGTH(TRUE) FROM "m$KPIs"',
    'SELECT UPPER(status) FROM "m$KPIs"',
    'SELECT TRIM(status) FROM "m$KPIs"',
    'SELECT SUBSTRING(status, 1, 1) FROM "m$KPIs"',
    'SELECT SUBSTRING(CAST(status AS TEXT), 1.5, 1) FROM "m$KPIs"',
])
def test_scorecard_text_operators_and_functions_reject_integer_or_boolean(sql):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    _, rows, error = evaluate_kpi_query(
        sql, [{"name": "status", "data_type": "int4"}], [[1]],
    )
    assert rows == [] and error is not None


def test_scorecard_text_operators_and_functions_allow_explicit_text_casts():
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    sql = (
        "SELECT CAST(status AS TEXT) LIKE '1%', LENGTH(CAST(status AS TEXT)), "
        "LOWER(CAST(status AS TEXT)), UPPER(CAST(status AS TEXT)), "
        "TRIM(CAST(status AS TEXT)), SUBSTRING(CAST(status AS TEXT), 1, 1) "
        'FROM "m$KPIs"'
    )
    columns, rows, error = evaluate_kpi_query(
        sql, [{"name": "status", "data_type": "int4"}], [[1]],
    )
    assert error is None and rows == [[1, 1, "1", "1", "1", "1"]]
    assert len(columns) == 6
    _, null_rows, null_error = evaluate_kpi_query(
        "SELECT NULL LIKE 'x%' FROM \"m$KPIs\"",
        [{"name": "status", "data_type": "int4"}], [[1]],
    )
    assert null_error is None and null_rows == [[None]]


@pytest.mark.parametrize("sql", [
    'SELECT status + TRUE FROM "m$KPIs"',
    'SELECT NULLIF(status, TRUE) FROM "m$KPIs"',
    'SELECT COALESCE(status, TRUE) FROM "m$KPIs"',
    'SELECT status FROM "m$KPIs" WHERE status',
    'SELECT status FROM "m$KPIs" WHERE status AND TRUE',
    'SELECT status FROM "m$KPIs" WHERE NOT status',
])
def test_scorecard_boolean_integer_signatures_are_rejected(sql):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    _, rows, error = evaluate_kpi_query(
        sql, [{"name": "status", "data_type": "int4"}], [[1], [None]],
    )
    assert rows == [] and error is not None


def test_scorecard_boolean_integer_controls_and_nullif_null_semantics():
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    columns = [{"name": "status", "data_type": "int4"}]
    for sql, expected in (
        ('SELECT status FROM "m$KPIs" WHERE TRUE ORDER BY status', [[1], [None]]),
        ('SELECT NULLIF(status, 1) FROM "m$KPIs" ORDER BY status', [[None], [None]]),
        ('SELECT NULLIF(status, NULL) FROM "m$KPIs" ORDER BY status', [[1], [None]]),
        ('SELECT status + 1 FROM "m$KPIs" ORDER BY status', [[2], [None]]),
    ):
        _, rows, error = evaluate_kpi_query(sql, columns, [[1], [None]])
        assert error is None and rows == expected


@pytest.mark.parametrize("sql,dialect,expected", [
    ("SELECT CASE WHEN status = 1 THEN status ELSE '3' END FROM \"m$KPIs\" ORDER BY status", "postgres", [[1], [3], [3]]),
    ("SELECT CASE WHEN status = 1 THEN CAST(status AS BIGINT) ELSE '3000000000' END FROM \"m$KPIs\" ORDER BY status", "postgres", [[1], [3000000000], [3000000000]]),
    ("SELECT CASE WHEN status = 1 THEN status ELSE '-2147483648' END FROM \"m$KPIs\" ORDER BY status", "postgres", [[1], [-2147483648], [-2147483648]]),
    ("SELECT CASE WHEN status = 1 THEN status ELSE '2147483647' END FROM \"m$KPIs\" ORDER BY status", "postgres", [[1], [2147483647], [2147483647]]),
    ("SELECT CASE WHEN status = 1 THEN CAST(status AS BIGINT) ELSE '9223372036854775807' END FROM \"m$KPIs\" ORDER BY status", "postgres", [[1], [9223372036854775807], [9223372036854775807]]),
    ("SELECT CASE WHEN status = 1 THEN CASE WHEN status = 1 THEN status ELSE '3' END ELSE '4' END FROM \"m$KPIs\" ORDER BY status", "postgres", [[1], [4], [4]]),
    ("SELECT CASE WHEN status = 1 THEN status ELSE CAST(NULL AS INTEGER) END FROM \"m$KPIs\" ORDER BY status", "postgres", [[1], [None], [None]]),
    ("SELECT CASE WHEN status = 1 THEN status ELSE IF(status = 2, '3', '4') END FROM \"m$KPIs\" ORDER BY status", "bigquery", [[4], [1], [3]]),
])
def test_scorecard_case_unknown_strings_coerce_to_integer_result_type(sql, dialect, expected):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    columns, rows, error = evaluate_kpi_query(
        sql, [{"name": "status", "data_type": "int4"}], [[1], [2], [None]],
        input_dialect=dialect,
    )
    assert error is None and rows == expected
    assert all(value is None or isinstance(value, int) for row in rows for value in row)


@pytest.mark.parametrize("literal", ["not_an_integer", "2147483648", "-2147483649", "9223372036854775808"])
def test_scorecard_case_rejects_invalid_or_out_of_range_integer_literals_even_when_unreachable(literal):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    sql = "SELECT CASE WHEN TRUE THEN status ELSE '" + literal + "' END FROM \"m$KPIs\""
    _, rows, error = evaluate_kpi_query(
        sql, [{"name": "status", "data_type": "int4"}], [[1]],
    )
    assert rows == [] and error is not None


def test_scorecard_4301_digit_integer_literal_uses_numeric_classification():
    from decimal import Decimal
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    literal = "9" * 4301
    sql = f'SELECT {literal} AS n FROM "m$KPIs"'
    columns, rows, error = evaluate_kpi_query(sql, ["status"], [[1]])
    assert error is None and isinstance(rows[0][0], Decimal)
    assert len(rows[0][0].as_tuple().digits) == 4301
    assert columns == ["n"]


def test_scorecard_case_rejects_bigint_overflow_for_bigint_context():
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    sql = "SELECT CASE WHEN TRUE THEN CAST(status AS BIGINT) ELSE '9223372036854775808' END FROM \"m$KPIs\""
    _, rows, error = evaluate_kpi_query(
        sql, [{"name": "status", "data_type": "int4"}], [[1]],
    )
    assert rows == [] and error is not None


@pytest.mark.parametrize("dialect,table,conditional,target,kind", [
    ("bigquery", "`m$KPIs`", "IF", "FLOAT", "float8"),
    ("bigquery", "`m$KPIs`", "IF", "FLOAT64", "float8"),
    ("tsql", "[m$KPIs]", "IIF", "FLOAT", "float8"),
    ("tsql", "[m$KPIs]", "IIF", "FLOAT(24)", "float4"),
    ("tsql", "[m$KPIs]", "IIF", "FLOAT(53)", "float8"),
    ("tsql", "[m$KPIs]", "IIF", "REAL", "float4"),
])
def test_source_float_cast_width_survives_conditional_inference(dialect, table, conditional, target, kind):
    """F2 / Bug-12410: source FLOAT width controls both values and metadata."""
    import struct
    from shared.semantic.kpi_rowset import evaluate_kpi_query, infer_kpi_query_output_types

    source = [{"name": "value", "type": "numeric"}]
    sql = f"SELECT {conditional}(value > 0, CAST(value AS {target}), NULL) AS x FROM {table}"
    columns, rows, error = evaluate_kpi_query(sql, source, [[D("16777217.25")]], input_dialect=dialect)
    expected = 16777217.25 if kind == "float8" else struct.unpack("!f", struct.pack("!f", 16777217.25))[0]
    assert error is None and rows == [[expected]]
    assert columns == [{"name": "x", "type": kind}]
    assert infer_kpi_query_output_types(sql, source, input_dialect=dialect) == [("x", kind)]


def test_boolean_projection_returns_boolean_values_and_nulls():
    """F3: numeric SQLite truth values must not leak through the REST boundary."""
    from shared.semantic.kpi_rowset import evaluate_kpi_query
    from src.api.routes import ExecuteResponse

    columns, rows, error = evaluate_kpi_query(
        'SELECT value > 0 AS positive FROM "m$KPIs" ORDER BY kpi_name',
        [{"name": "kpi_name", "type": "text"}, {"name": "value", "type": "numeric"}],
        [["a", D(1)], ["b", D(-1)], ["c", None]],
    )
    assert error is None and columns == [{"name": "positive", "type": "boolean"}]
    assert rows == [[True], [False], [None]]
    assert [type(row[0]) for row in rows] == [bool, bool, type(None)]
    response = ExecuteResponse(columns=["positive"], rows=[{"positive": row[0]} for row in rows],
                             route_type="kpi_metadata", aggregate_id=None, execution_ms=0,
                             bytes_processed=0, rows_returned=3)
    assert json.loads(response.model_dump_json())["rows"] == [
        {"positive": True}, {"positive": False}, {"positive": None},
    ]
