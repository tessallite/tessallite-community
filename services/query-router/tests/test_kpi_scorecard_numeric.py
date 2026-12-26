"""Restored KPI scorecard numeric and SQL11 guards."""
from decimal import Decimal as D

import pytest


def _evaluate(sql, rows, columns=("kpi_name", "value", "target")):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    _, out, error = evaluate_kpi_query(sql, list(columns), rows)
    return out, error


def test_scorecard_statement_work_is_bounded(monkeypatch):
    """SQL instructions and Python frame replay share one statement budget."""
    from shared.config.settings import get_settings
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    columns = ["kpi_name", "value"]
    rows = [[f"kpi{i}", i] for i in range(20)]
    six_way = 'SELECT COUNT(*) FROM "m$KPIs" a, "m$KPIs" b, "m$KPIs" c, "m$KPIs" d, "m$KPIs" e, "m$KPIs" f'
    _, out, error = evaluate_kpi_query(six_way, columns, rows)
    assert out == [] and error is not None and "needs more work" in error
    _, out, error = evaluate_kpi_query('SELECT COUNT(*) FROM "m$KPIs" a, "m$KPIs" b', columns, rows)
    assert error is None and out == [[400]]

    monkeypatch.setattr(get_settings(), "KPI_STATEMENT_MAX_STEPS", 100_000)
    columns = [{"name": "status", "data_type": "int4"}, {"name": "v", "data_type": "real"}]
    rows = [[i, 1.0] for i in range(1000)]
    for aggregate in ("SUM", "AVG"):
        sql = (f'SELECT {aggregate}(v) OVER (ORDER BY status ROWS BETWEEN 499 PRECEDING '
               'AND CURRENT ROW) AS x FROM "m$KPIs" ORDER BY status')
        _, out, error = evaluate_kpi_query(sql, columns, rows)
        assert out == [] and error is not None and "needs more work" in error
        # A cumulative frame does no replay and still fits the same budget.
        _, out, error = evaluate_kpi_query(sql.replace("499 PRECEDING", "UNBOUNDED PRECEDING"), columns, rows)
        assert error is None and len(out) == 1000
        assert out[-1] == ([1000.0] if aggregate == "SUM" else [1.0])


@pytest.mark.parametrize("dialect,function", [("bigquery", "IF"), ("tsql", "IIF"), ("postgres", None)])
@pytest.mark.parametrize("projection,tail,expected,kind", [
    ("kpi_name", "WHERE {chosen} > 2 ORDER BY kpi_name", [["b"]], "text"),
    ("SUM({chosen})", "", [[D("13.75")]], "numeric"),
    ("{chosen} + 0.1", "ORDER BY kpi_name", [[D("1.35")], [D("12.6")], [D("0.1")]], "numeric"),
    ("{chosen}", "ORDER BY kpi_name", [[D("1.25")], [D("12.5")], [D(0)]], "numeric"),
    ("MIN({chosen}), COUNT(DISTINCT {chosen})", "", [[D(0), 3]], "numeric"),
    ("kpi_name", "WHERE {chosen} IN (SELECT value FROM {table}) ORDER BY kpi_name", [["a"], ["b"]], "text"),
])
def test_scorecard_conditionals_share_exact_case_semantics(dialect, function, projection, tail, expected, kind):
    """Bug-12129: IF/IIF enter the CASE numeric/type owner before use."""
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    chosen = (f"{function}(value > 0, value, 0)" if function else
              "CASE WHEN value > 0 THEN value ELSE 0 END")
    table = {"bigquery": "`m$KPIs`", "tsql": "[m$KPIs]", "postgres": '"m$KPIs"'}[dialect]
    sql = (f"SELECT {projection} FROM {table} {tail}").format(chosen=chosen, table=table)
    meta, out, error = evaluate_kpi_query(
        sql, [{"name": "kpi_name", "type": "text"}, {"name": "value", "type": "numeric"}],
        [["a", D("1.25")], ["b", D("12.5")], ["c", None]], input_dialect=dialect,
    )
    assert error is None and out == expected
    assert [type(row[0]) for row in out] == [type(row[0]) for row in expected]
    assert meta[0]["type"] == kind


@pytest.mark.parametrize("dialect,function", [("bigquery", "IF"), ("tsql", "IIF")])
@pytest.mark.parametrize("expression,expected,kind", [
    ("SUM({f}(value > 0, value, 0))", [[D("0.3")]], "numeric"),
    ("{f}(NULL, value, 0)", [[D(0)], [D(0)]], "numeric"),
    ("CASE WHEN TRUE THEN {f}(value > 0, value, 0) ELSE 0 END", [[D("0.1")], [D("0.2")]], "numeric"),
    ("{f}(TRUE, {f}(value > 0, value, 0), 0)", [[D("0.1")], [D("0.2")]], "numeric"),
    ("{f}(TRUE, CAST(value AS VARCHAR), 'other')", [["0.1"], ["0.2"]], "text"),
    ("{f}(FALSE, CAST(value AS FLOAT), 0)", [[0.0], [0.0]], "float8"),
    ("{f}(TRUE, 1, 0)", [[1], [1]], "int4"),
])
def test_scorecard_conditional_branches_keep_exact_null_nested_and_cast_types(dialect, function, expression, expected, kind):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    table = "`m$KPIs`" if dialect == "bigquery" else "[m$KPIs]"
    meta, out, error = evaluate_kpi_query(
        f"SELECT {expression.format(f=function)} AS x FROM {table}",
        [{"name": "value", "type": "numeric"}], [[D("0.1")], [D("0.2")]], input_dialect=dialect,
    )
    assert error is None and out == expected
    assert [type(row[0]) for row in out] == [type(row[0]) for row in expected]
    assert meta == [{"name": "x", "type": kind}]


@pytest.mark.parametrize("dialect,function", [("bigquery", "IF"), ("tsql", "IIF")])
@pytest.mark.parametrize("frame", ["RANGE BETWEEN 1 PRECEDING AND CURRENT ROW", "ROWS BETWEEN 1 PRECEDING AND CURRENT ROW"])
def test_scorecard_conditional_window_keys_use_exact_frame_policy(dialect, function, frame):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    table = "`m$KPIs`" if dialect == "bigquery" else "[m$KPIs]"
    _, out, error = evaluate_kpi_query(
        f"SELECT SUM(value) OVER (ORDER BY {function}(value > 0, value, 0) {frame}) FROM {table}",
        ["value"], [[D(1)], [D(2)], [D(3)]], input_dialect=dialect,
    )
    if frame.startswith("RANGE"):
        assert out == [] and "numeric offset RANGE frames" in error
    else:
        assert error is None and out == [[D(1)], [D(3)], [D(5)]]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("integer", ["1", "1 + 0", "CAST(1 AS INTEGER)", "COUNT(*)", "LENGTH(kpi_name)"])
@pytest.mark.parametrize("operation,projection,expected", [
    ("UNION", "COUNT(*)", 1),
    ("UNION ALL", "SUM(DISTINCT x)", D(1)),
    ("UNION ALL", "COUNT(DISTINCT x)", 1),
    ("INTERSECT", "COUNT(*)", 1),
    ("EXCEPT", "COUNT(*)", 0),
])
def test_scorecard_compound_numeric_values_share_one_representation(reverse, integer, operation, projection, expected):
    branches = [f'SELECT {integer} AS x FROM "m$KPIs"', 'SELECT value AS x FROM "m$KPIs"']
    if reverse:
        branches.reverse()
    out, error = _evaluate(
        f'SELECT {projection} FROM ({f" {operation} ".join(branches)}) t', [["A", D("1.00"), D(0)]],
    )
    assert error is None and out == [[expected]]
    assert type(out[0][0]) is type(expected)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("projection,expected", [
    ("MIN(x)", [[D(1)]]), ("MAX(x)", [[D(2)]]),
    ("x", [[D(1)], [D(2)]]),
])
def test_scorecard_compound_numeric_order_and_extrema(reverse, projection, expected):
    branches = ['SELECT 2 AS x FROM "m$KPIs"', 'SELECT value AS x FROM "m$KPIs"']
    if reverse:
        branches.reverse()
    out, error = _evaluate(
        f'SELECT {projection} FROM ({" UNION ALL ".join(branches)}) t ORDER BY 1',
        [["A", D("1.00"), D(0)]],
    )
    assert error is None and out == expected
    assert all(isinstance(row[0], D) for row in out)


@pytest.mark.parametrize("rhs,expected", [
    ('SELECT 1 FROM "m$KPIs"', [["A", 1, 0], ["B", 0, 1], ["C", None, None]]),
    ('SELECT 1 + 0 FROM "m$KPIs"', [["A", 1, 0], ["B", 0, 1], ["C", None, None]]),
    ('SELECT COUNT(*) FROM "m$KPIs" WHERE kpi_name = \'A\'', [["A", 1, 0], ["B", 0, 1], ["C", None, None]]),
    ('SELECT 1 FROM "m$KPIs" UNION ALL SELECT NULL FROM "m$KPIs"',
     [["A", 1, 0], ["B", None, None], ["C", None, None]]),
    ('SELECT 1 FROM "m$KPIs" WHERE FALSE', [["A", 0, 1], ["B", 0, 1], ["C", 0, 1]]),
    ('SELECT NULL FROM "m$KPIs"', [["A", None, None], ["B", None, None], ["C", None, None]]),
    ('SELECT CASE WHEN j.kpi_name = k.kpi_name THEN 1 ELSE NULL END FROM "m$KPIs" j',
     [["A", 1, 0], ["B", None, None], ["C", None, None]]),
])
def test_scorecard_numeric_subquery_membership_keeps_sql_null_semantics(rhs, expected):
    out, error = _evaluate(
        f'SELECT kpi_name, (value + 0) IN ({rhs}), (value + 0) NOT IN ({rhs}) '
        'FROM "m$KPIs" k ORDER BY kpi_name',
        [["A", D(1), None], ["B", D(2), None], ["C", None, None]],
    )
    assert error is None and out == expected


def test_scorecard_numeric_subquery_membership_coerces_either_side_and_nested_stars():
    rows = [["A", D("1.00"), 1], ["B", D(2), 3]]
    # The integer side is declared separately from the decimal side.
    out, error = _evaluate(
        'SELECT kpi_name FROM "m$KPIs" WHERE status IN (SELECT value FROM "m$KPIs") ORDER BY kpi_name', rows,
        ("kpi_name", "value", "status"),
    )
    assert error is None and out == [["A"]]
    out, error = _evaluate(
        'SELECT COUNT(DISTINCT x), MIN(x), MAX(x) FROM ('
        'SELECT * FROM (SELECT status AS x FROM "m$KPIs") s '
        'UNION ALL SELECT value AS x FROM "m$KPIs") t', rows,
        ("kpi_name", "value", "status"),
    )
    assert error is None and out == [[3, D(1), D(3)]]


@pytest.mark.parametrize("expression", ["999999999999999999999", "CAST('1e400' AS NUMERIC)"])
def test_scorecard_numeric_literals_do_not_use_binary_float_range(expression):
    out, error = _evaluate(f'SELECT {expression} FROM "m$KPIs"', [["A", D(1), D(0)]])
    expected = D("1e400" if expression.startswith("CAST") else expression)
    assert error is None and out == [[expected]] and isinstance(out[0][0], D)


@pytest.mark.parametrize("sql,expected", [
    ('SELECT kpi_name FROM "m$KPIs" ORDER BY CAST(value AS TEXT)', [["B"], ["A"]]),
    ('SELECT kpi_name FROM "m$KPIs" WHERE CAST(value AS TEXT) = \'02\'', []),
    ('SELECT kpi_name FROM "m$KPIs" WHERE CAST(value AS VARCHAR) < \'2\'', [["B"]]),
    ('SELECT MIN(CAST(value AS TEXT)), MAX(CAST(value AS TEXT)) FROM "m$KPIs"', [["10", "2"]]),
    ('SELECT x, COUNT(*) FROM (SELECT CAST(value AS TEXT) AS x FROM "m$KPIs") t GROUP BY x ORDER BY x',
     [["10", 1], ["2", 1]]),
    ('SELECT COUNT(*) FROM (SELECT CAST(value AS TEXT) AS x FROM "m$KPIs" '
     'UNION SELECT \'02\' AS x FROM "m$KPIs") t', [[3]]),
    ('SELECT COUNT(DISTINCT CAST(evaluated_at AS TEXT)) FROM "m$KPIs"', [[2]]),
    ('SELECT CAST(ROUND(-0.004, 2) AS TEXT) FROM "m$KPIs" LIMIT 1', [["0.00"]]),
    ('SELECT CAST(ROUND(1234::numeric, -2) AS TEXT) FROM "m$KPIs" LIMIT 1', [["1200"]]),
    ('SELECT CAST((0.000001 / 3) AS TEXT) FROM "m$KPIs" LIMIT 1', [["0.000000333333333333333333"]]),
    ('SELECT kpi_name FROM "m$KPIs" ORDER BY CAST(evaluated_at AS TEXT)', [["B"], ["A"]]),
    ('SELECT kpi_name FROM "m$KPIs" WHERE CAST(evaluated_at AS TEXT) = \'2024-01-01T00:00:00+00:00\'', [["A"]]),
    # Numeric and instant semantics remain in force before the cast.
    ('SELECT kpi_name FROM "m$KPIs" WHERE value = \'02\'', [["A"]]),
    ('SELECT COUNT(DISTINCT evaluated_at) FROM "m$KPIs"', [[1]]),
])
def test_scorecard_explicit_text_casts_use_text_comparison_and_collation(sql, expected):
    """Bug-12072 and Bug-14185. Text casts expose PostgreSQL's comparisons and numeric text."""
    out, error = _evaluate(sql, [["A", D(2), D(0), "2024-01-01T00:00:00+00:00"],
                                 ["B", D(10), D(0), "2023-12-31T19:00:00-05:00"]],
                           ("kpi_name", "value", "target", "evaluated_at"))
    assert error is None and out == expected


@pytest.mark.parametrize("expression,expected", [
    ("NULLIF(value, status)", [[None], [D("0.5")], [None]]),
    ("NULLIF(status, value)", [[None], [D(2)], [None]]),
])
def test_scorecard_numeric_nullif_coerces_integer_expression_inputs(expression, expected):
    """Bug-12078: a cast after NULLIF cannot repair its input comparison."""
    out, error = _evaluate(f'SELECT {expression} FROM "m$KPIs" ORDER BY kpi_name',
                           [["A", D(1), 1], ["B", D("0.5"), 2], ["C", D(2), 2]],
                           ("kpi_name", "value", "status"))
    assert error is None and out == expected


@pytest.mark.parametrize("function", ["LAG", "LEAD"])
@pytest.mark.parametrize("default", ["status", "status + 0"])
def test_scorecard_numeric_window_defaults_share_the_value_representation(function, default):
    """Bug-12078 extends the previous literal-default matrix to expressions."""
    out, error = _evaluate(
        f'SELECT MIN(x), COUNT(DISTINCT x) FROM (SELECT {function}(value, 1, {default}) '
        'OVER (ORDER BY kpi_name) AS x FROM "m$KPIs") t',
        [["A", D(1), 1], ["B", D("0.5"), 2], ["C", D(2), 2]],
        ("kpi_name", "value", "status"),
    )
    assert error is None and out == [[D("0.5"), 2]]


@pytest.mark.parametrize("expression", [
    "COALESCE(CAST(NULL AS DOUBLE PRECISION), NULLIF(value, status))",
    "CASE WHEN TRUE THEN NULLIF(value, status) ELSE CAST(NULL AS DOUBLE PRECISION) END",
])
def test_scorecard_nested_numeric_coercion_keeps_inner_comparisons(expression):
    """Bug-12078/12079: copying an outer cast must retain inner coercion."""
    out, error = _evaluate(f'SELECT {expression} FROM "m$KPIs" ORDER BY kpi_name',
                           [["A", D(1), 1], ["B", D("0.5"), 2]], ("kpi_name", "value", "status"))
    assert error is None and out == [[None], [0.5]] and isinstance(out[1][0], float)


@pytest.mark.parametrize("sql,expected", [
    ('SELECT CAST(9007199254740993 AS DOUBLE PRECISION) FROM "m$KPIs" LIMIT 1', [[9007199254740992.0]]),
    ('SELECT CAST(value AS DOUBLE PRECISION) + 1 FROM "m$KPIs" ORDER BY kpi_name',
     [[9007199254740992.0], [2.5]]),
    ('SELECT kpi_name FROM "m$KPIs" WHERE CAST(value AS DOUBLE PRECISION) = 9007199254740992::NUMERIC', [["Large"]]),
    ('SELECT MIN(x) FROM (SELECT CAST(value AS DOUBLE PRECISION) AS x FROM "m$KPIs" '
     'UNION ALL SELECT status AS x FROM "m$KPIs") t', [[1.0]]),
    ('SELECT GREATEST(CAST(value AS DOUBLE PRECISION), NULL, status) FROM "m$KPIs" ORDER BY kpi_name',
     [[9007199254740992.0], [2.0]]),
    ('SELECT CASE WHEN status = 1 THEN CAST(value AS DOUBLE PRECISION) ELSE value END FROM "m$KPIs" ORDER BY kpi_name',
     [[9007199254740992.0], [1.5]]),
    ('SELECT COALESCE(CAST(NULL AS DOUBLE PRECISION), value) FROM "m$KPIs" ORDER BY kpi_name',
     [[9007199254740992.0], [1.5]]),
    ('SELECT NULLIF(CAST(value AS DOUBLE PRECISION), value) FROM "m$KPIs" ORDER BY kpi_name', [[None], [None]]),
    ('SELECT LAG(CAST(value AS DOUBLE PRECISION), 1, status) OVER (ORDER BY kpi_name) FROM "m$KPIs" ORDER BY kpi_name',
     [[1.0], [9007199254740992.0]]),
    ('SELECT kpi_name FROM "m$KPIs" WHERE CAST(value AS DOUBLE PRECISION) IN '
     '(SELECT 9007199254740992::NUMERIC FROM "m$KPIs")', [["Large"]]),
])
def test_scorecard_explicit_floating_casts_keep_requested_numeric_semantics(sql, expected):
    """Bug-12079: explicit approximate arithmetic keeps its requested type."""
    out, error = _evaluate(sql, [["Large", D("9007199254740993"), 1], ["Small", D("1.5"), 2]],
                           ("kpi_name", "value", "status"))
    assert error is None and out == expected
    assert [[type(v) for v in row] for row in out] == [[type(v) for v in row] for row in expected]


@pytest.mark.parametrize("sql,kind,expected", [
    ('SELECT status FROM (SELECT status FROM "m$KPIs" UNION ALL SELECT value AS status FROM "m$KPIs") t',
     "numeric", [[D(1)], [D("1.5")]]),
    ('SELECT value FROM (SELECT CAST(value AS TEXT) AS value FROM "m$KPIs") t', "text", [["1.5"]]),
    ('SELECT value FROM (SELECT CAST(value AS DOUBLE PRECISION) AS value FROM "m$KPIs") t', "float8", [[1.5]]),
])
def test_scorecard_derived_output_metadata_carries_the_expression_type(sql, kind, expected):
    """Bug-12080: an output name never reinstates its old source type."""
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    columns, out, error = evaluate_kpi_query(sql, [{"name": "value", "data_type": "numeric"},
                                                  {"name": "status", "data_type": "int4"}], [[D("1.5"), 1]])
    assert error is None and out == expected
    assert columns == [{"name": "status" if kind == "numeric" else "value", "type": kind}]


@pytest.mark.parametrize("expression,expected", [
    ("GREATEST(value, 1)", D("1")),
    ("LEAST(1, value)", D("0.1")),
    ("GREATEST(value, target)", D("0.2")),
    ("LEAST(value, target)", D("0.1")),
    ("GREATEST(NULL, value, 1)", D("1")),
    ("LEAST(NULL, value, 1)", D("0.1")),
    ("GREATEST(NULL, value, NULL)", D("0.1")),
    ("GREATEST(value, 9007199254740993)", D("9007199254740993")),
])
def test_scorecard_decimal_extrema_compare_numeric_operands(expression, expected):
    """Bug-11878: storage classes never choose a decimal floor or cap."""
    out, error = _evaluate(f'SELECT {expression} FROM "m$KPIs"', [["A", D("0.1"), D("0.2")]])
    assert error is None and out == [[expected]]
    assert isinstance(out[0][0], D)


def test_scorecard_decimal_extrema_filters_are_numeric():
    out, error = _evaluate(
        'SELECT kpi_name FROM "m$KPIs" WHERE GREATEST(value, target) > 1',
        [["A", D("0.1"), D("0.2")]],
    )
    assert error is None and out == []


@pytest.mark.parametrize("query,rows,expected", [
    (
        'SELECT MIN(v) FROM (SELECT MIN(value) AS v FROM "m$KPIs" '
        'GROUP BY kpi_name) x',
        [["Small", D("2"), 0], ["Large", D("10"), 0]],
        [[D("2")]],
    ),
    (
        'SELECT MAX(v) FROM (SELECT MAX(value) AS v FROM "m$KPIs" '
        'GROUP BY kpi_name) x',
        [["Small", D("2"), 0], ["Large", D("10"), 0]],
        [[D("10")]],
    ),
    (
        'SELECT kpi_name, MIN(value) AS minimum FROM "m$KPIs" '
        'GROUP BY kpi_name ORDER BY minimum',
        [["Small", D("2"), 0], ["Large", D("10"), 0]],
        [["Small", D("2")], ["Large", D("10")]],
    ),
    (
        'SELECT COUNT(DISTINCT v) FROM (SELECT MIN(value) AS v FROM "m$KPIs" '
        'GROUP BY kpi_name) x',
        [["Scale twin", D("1.00"), 0], ["Scale one", D("1.0"), 0]],
        [[1]],
    ),
])
def test_scorecard_numeric_min_max_results_keep_decimal_collation(query, rows, expected):
    out, error = _evaluate(query, rows)
    assert error is None and out == expected


@pytest.mark.parametrize("query,rows,expected", [
    (
        'SELECT MIN((SELECT value)), MAX((SELECT value)) FROM "m$KPIs"',
        [["A", D("2"), 0], ["B", D("10"), 0]],
        [[D("2"), D("10")]],
    ),
    (
        'SELECT kpi_name FROM "m$KPIs" ORDER BY (SELECT value)',
        [["A", D("2"), 0], ["B", D("10"), 0]],
        [["A"], ["B"]],
    ),
    (
        'SELECT MIN((SELECT j.value FROM "m$KPIs" j '
        'WHERE j.kpi_name = k.kpi_name)) FROM "m$KPIs" k',
        [["A", D("1.0"), 0], ["B", D("1.00"), 0]],
        [[D("1.0")]],
    ),
    (
        'SELECT COUNT(DISTINCT (SELECT value)) FROM "m$KPIs"',
        [["A", D("1.0"), 0], ["B", D("1.00"), 0]],
        [[1]],
    ),
    (
        'SELECT MIN((SELECT value FROM "m$KPIs" x WHERE x.kpi_name = \'missing\')) '
        'FROM "m$KPIs"',
        [["A", D("2"), 0]],
        [[None]],
    ),
    (
        'SELECT MIN((SELECT CAST(value AS TEXT))) FROM "m$KPIs"',
        [["A", D("2"), 0], ["B", D("10"), 0]],
        [["10"]],
    ),
])
def test_scorecard_scalar_numeric_subqueries_keep_comparison_semantics(query, rows, expected):
    """SQL11-KPI-01: scalar values need collation before their consumers run."""
    out, error = _evaluate(query, rows)
    assert error is None and out == expected


@pytest.mark.parametrize("predicate,expected", [
    ("(value + 0, target) = (2, 0)", [["A"]]),
    ("(value + 0, target) > (9, 0)", [["B"]]),
    ("(value + 0, target) IN ((2, 0), (10, 0))", [["A"], ["B"]]),
    ("(value + 0, target) IN (SELECT 2, 0)", [["A"]]),
    ("(value + 0, target) NOT IN (SELECT 2, 0)", [["B"]]),
    ("(value + 0, target) NOT IN (SELECT NULL, 0)", []),
    ("(value + 0, target) IS NOT DISTINCT FROM (2, 0)", [["A"]]),
    ("(value + 0, target) IS NOT DISTINCT FROM (NULL, 0)", [["N"]]),
    ("(value + 0, target) IS DISTINCT FROM (2, 0)", [["B"], ["N"]]),
    ("(value + 0, target) BETWEEN (1, 0) AND (3, 0)", [["A"]]),
])
def test_sql11_kpi_row_comparison(predicate, expected):
    """SQL11-KPI-ROW-COMPARISON: exact row comparisons retain SQL NULL semantics."""
    out, error = _evaluate(
        f'SELECT kpi_name FROM "m$KPIs" WHERE {predicate} ORDER BY kpi_name',
        [["A", D("2"), D("0")], ["B", D("10"), D("0")], ["N", None, D("0")]],
    )
    assert error is None
    assert out == expected


def test_sql11_kpi_row_comparison_projected_unknown_and_empty_rhs():
    rows = [["N", None, D("0")]]
    out, error = _evaluate(
        'SELECT (value + 0, target) NOT IN (SELECT 2, 0) FROM "m$KPIs"', rows,
    )
    assert error is None and out == [[None]]
    out, error = _evaluate(
        'SELECT (value + 0, target) NOT IN (SELECT value, target FROM "m$KPIs" WHERE FALSE) FROM "m$KPIs"', rows,
    )
    assert error is None and out == [[True]]


def test_sql11_kpi_nested_relation_exact_sum():
    """SQL11-KPI-NESTED-RELATION retains exact values and result kind through wrappers."""
    for depth in (1, 2, 3):
        source = 'SELECT value, kpi_name FROM "m$KPIs"'
        for i in range(depth):
            source = f"SELECT * FROM ({source}) AS x{i}"
        out, error = _evaluate(
            f"SELECT SUM(value) AS total FROM ({source}) AS final",
            [["A", D("0.1"), D("0")], ["B", D("0.2"), D("0")]],
        )
        assert error is None and out == [[D("0.3")]]
        assert isinstance(out[0][0], D)
    out, error = _evaluate(
        'SELECT value + 0 FROM ((SELECT value FROM "m$KPIs")) AS x',
        [["A", D("9007199254740993.1"), D("0")]],
    )
    assert error is None and out == [[D("9007199254740993.1")]]
    assert isinstance(out[0][0], D)
    out, error = _evaluate(
        "SELECT AVG(value) AS mean FROM (SELECT * FROM ((SELECT value, kpi_name FROM \"m$KPIs\")) AS inner_rows WHERE value > 0) AS filtered",
        [["A", D("0.1"), D("0")], ["B", D("0.2"), D("0")]],
    )
    assert error is None and out == [[D("0.15")]]
    assert isinstance(out[0][0], D)


def test_sql11_kpi_nested_relation():
    """SQL11-KPI-NESTED-RELATION: relation subqueries are not scalar values."""
    out, error = _evaluate(
        'SELECT value FROM ((SELECT value FROM "m$KPIs")) AS x ORDER BY value',
        [["A", D("2"), 0], ["B", D("10"), 0]],
    )
    assert error is None
    assert [D(str(row[0])) for row in out] == [D("2"), D("10")]


def test_scorecard_unknown_column_inside_derived_kpi_query_is_controlled_and_correlated_scopes_survive():
    out, error = _evaluate(
        'SELECT x FROM (SELECT x FROM "m$KPIs") t', [["A", D(1), D(0)]]
    )
    assert out == [] and error is not None and "RecursionError" not in error
    out, error = _evaluate(
        'SELECT kpi_name FROM "m$KPIs" k WHERE value = '
        '(SELECT MAX(j.value) FROM "m$KPIs" j WHERE j.kpi_name = k.kpi_name) '
        'ORDER BY kpi_name',
        [["A", D(1), D(0)], ["B", D(2), D(0)]],
    )
    assert error is None and out == [["A"], ["B"]]


@pytest.mark.parametrize("expression,expected", [
    ("LAG(value) OVER (ORDER BY kpi_name)", [[None], [D("0.1")]]),
    ("LEAD(value) OVER (ORDER BY kpi_name)", [[D("0.2")], [None]]),
    ("LAG(value, 1, 0.3) OVER (ORDER BY kpi_name)", [[D("0.3")], [D("0.1")]]),
    ("FIRST_VALUE(value) OVER (ORDER BY kpi_name)", [[D("0.1")], [D("0.1")]]),
    ("LAST_VALUE(value) OVER (ORDER BY kpi_name)", [[D("0.1")], [D("0.2")]]),
    ("NTH_VALUE(value, 2) OVER (ORDER BY kpi_name)", [[None], [D("0.2")]]),
])
def test_scorecard_value_windows_preserve_decimal_type(expression, expected):
    rows = [["A", D("0.1"), D("0.2")], ["B", D("0.2"), D("0.1")]]
    out, error = _evaluate(f'SELECT {expression} AS v FROM "m$KPIs" ORDER BY kpi_name', rows)
    assert error is None and out == expected
    assert all(r[0] is None or isinstance(r[0], D) for r in out)
    out, error = _evaluate(
        f'SELECT kpi_name FROM (SELECT kpi_name, {expression} AS v FROM "m$KPIs") t WHERE v > 1', rows,
    )
    assert error is None and out == []


@pytest.mark.parametrize("expression", ["SQRT(value)", "POWER(value, 2)", "FLOOR(value)", "SIGN(value)"])
def test_scorecard_unimplemented_decimal_functions_refuse(expression):
    out, error = _evaluate(f'SELECT {expression} FROM "m$KPIs"', [["A", D("0.1"), D("0.2")]])
    assert out == [] and "exact decimal" in error


@pytest.mark.parametrize("frame", [
    "RANGE BETWEEN 0.15 PRECEDING AND CURRENT ROW",
    "RANGE BETWEEN CURRENT ROW AND 0.15 FOLLOWING",
    "RANGE BETWEEN 0 PRECEDING AND 1 FOLLOWING",
])
def test_scorecard_decimal_offset_range_frames_refuse(frame):
    """Bug-11880: SQLite TEXT keys cannot decide exact numeric distance."""
    out, error = _evaluate(
        f'SELECT kpi_name, SUM(value) OVER (ORDER BY target {frame}) FROM "m$KPIs"',
        [["A", D("0.1"), D("0.2")], ["B", D("0.2"), D("0.1")]],
    )
    assert out == [] and "numeric offset RANGE frames" in error


@pytest.mark.parametrize("frame", [
    "ROWS BETWEEN 1 PRECEDING AND CURRENT ROW",
    "RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW",
])
def test_scorecard_decimal_row_and_peer_frames_stay_exact(frame):
    out, error = _evaluate(
        f'SELECT kpi_name, SUM(value) OVER (ORDER BY target {frame}) FROM "m$KPIs" ORDER BY target',
        [["A", D("0.1"), D("0.2")], ["B", D("0.2"), D("0.1")]],
    )
    assert error is None and out == [["B", D("0.2")], ["A", D("0.3")]]


@pytest.mark.parametrize("selector,when,extra", [
    ("kpi_name", "'A'", ""),
    ("value", "0.1", ""),
    ("evaluated_at", "TIMESTAMPTZ '2026-10-18 13:00:00+01:00'", ""),
    ("CASE kpi_name WHEN 'A' THEN 9007199254740993::BIGINT ELSE NULL END",
     "9007199254740993::NUMERIC", "WHEN 0::REAL THEN target"),
    ("(RANDOM() > 0)", "FALSE", "WHEN TRUE THEN target"),
    ("CAST(RANDOM() AS BIGINT)", "-1::NUMERIC", "WHEN 1::REAL THEN target"),
    ("(evaluated_at > TIMESTAMPTZ '2026-10-18 13:00:00+01:00')", "FALSE", ""),
])
def test_scorecard_simple_case_selector_type_is_independent_of_numeric_results(monkeypatch, selector, when, extra):
    import sqlite3

    original_connect = sqlite3.connect
    calls = []

    def volatile_selector():
        value = -1 if len(calls) % 2 == 0 else 1
        calls.append(value)
        return value

    def connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connection.create_function("RANDOM", 0, volatile_selector)
        return connection

    monkeypatch.setattr(sqlite3, "connect", connect)
    out, error = _evaluate(
        f'SELECT CASE {selector} WHEN {when} THEN value {extra} ELSE target END AS chosen '
        'FROM "m$KPIs" ORDER BY kpi_name',
        [["A", D("0.1"), D("0.2"), "2026-10-18T12:00:00Z"],
         ["B", D("0.3"), D("0.4"), "2026-10-18T15:00:00Z"]],
        columns=("kpi_name", "value", "target", "evaluated_at"),
    )
    assert error is None and out == [[D("0.1")], [D("0.4")]]
    assert all(isinstance(r[0], D) for r in out)
    assert calls == ([-1, 1] if "RANDOM()" in selector else [])


@pytest.mark.parametrize("selector,when,source", [
    ("value", "0.10", '"m$KPIs"'),
    ("t.kpi_name", "0.10", '(SELECT value AS kpi_name FROM "m$KPIs") t'),
    ("0.10", "t.kpi_name", '(SELECT value AS kpi_name FROM "m$KPIs") t'),
    ("t.kpi_name + 0", "0.10", '(SELECT value AS kpi_name FROM "m$KPIs") t'),
    ("t.renamed", "0.10", '(SELECT value AS renamed, kpi_name FROM "m$KPIs") t'),
    ("t.value", "'A'", '(SELECT kpi_name AS value, kpi_name FROM "m$KPIs") t'),
    ("'A'", "t.value", '(SELECT kpi_name AS value, kpi_name FROM "m$KPIs") t'),
])
def test_scorecard_simple_case_uses_operand_source_types(selector, when, source):
    out, error = _evaluate(
        f"SELECT CASE {selector} WHEN {when} THEN 'match' ELSE 'other' END "
        f"FROM {source} ORDER BY kpi_name",
        [["A", D("0.1"), D(0)], ["B", D("0.2"), D(0)]],
    )
    assert error is None and out == [["match"], ["other"]]


@pytest.mark.parametrize("aggregate", ["SUM", "AVG", "MIN", "MAX"])
def test_scorecard_decimal_filter_over_chain_composes(aggregate):
    """Bug-11882: COLLATE belongs outside the completed FILTER/OVER chain."""
    rows = [["A", D("0.1"), D("0.2"), 1], ["B", D("0.2"), D("0.1"), 0]]
    columns = ("kpi_name", "value", "target", "status")
    expr = f"{aggregate}(value) FILTER (WHERE status = 1) OVER ()"
    out, error = _evaluate(f'SELECT {expr} AS total FROM "m$KPIs" ORDER BY kpi_name', rows, columns)
    assert error is None and out == [[D("0.1")], [D("0.1")]]
    assert all(isinstance(r[0], D) for r in out)
    out, error = _evaluate(
        f'SELECT {expr} + target AS total FROM "m$KPIs" ORDER BY kpi_name', rows, columns,
    )
    assert error is None and out == [[D("0.3")], [D("0.2")]]
    out, error = _evaluate(
        f'SELECT kpi_name FROM (SELECT kpi_name, {expr} AS total FROM "m$KPIs") t WHERE total > 1',
        rows, columns,
    )
    assert error is None and out == []


@pytest.mark.parametrize("expression,expected", [
    ("0.12345678901234567890123456789", D("0.12345678901234567890123456789")),
    ("ROUND(0.12345678901234567890123456789, 25)", D("0.1234567890123456789012346")),
    ("GREATEST(0.12345678901234567890123456789, value)", D("0.12345678901234567890123456789")),
])
def test_scorecard_fractional_literals_stay_exact(expression, expected):
    """Bug-11884: literal leaves obey the same exactness as KPI columns."""
    out, error = _evaluate(f'SELECT {expression} FROM "m$KPIs"', [["A", D("0.1"), D(0)]])
    assert error is None and out == [[expected]]
    assert isinstance(out[0][0], D)


@pytest.mark.parametrize("expression", ["SQRT(0.1)", "POWER(0.1, 2)"])
def test_scorecard_unimplemented_fractional_literal_functions_refuse(expression):
    out, error = _evaluate(f'SELECT {expression} FROM "m$KPIs"', [["A", D("0.1"), D(0)]])
    assert out == [] and "exact decimal" in error


@pytest.mark.parametrize("dialect", ["postgres", "bigquery"])
@pytest.mark.parametrize("function", ["GREATEST", "LEAST"])
def test_scorecard_extrema_preserve_authored_null_policy(dialect, function):
    """Bug-11885: SQLGlot's dialect NULL policy survives Decimal lowering."""
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    _, out, error = evaluate_kpi_query(
        f'SELECT {function}(value, NULL), {function}(NULL, value), {function}(NULL, NULL) FROM "m$KPIs"',
        ["value"], [[D("0.1")]], input_dialect=dialect,
    )
    expected = D("0.1") if dialect == "postgres" else None
    assert error is None and out == [[expected, expected, None]]


@pytest.mark.parametrize("sql,expected", [
    # Bug-11718: results past 38 significant digits stay exact.
    ("SELECT value + target FROM \"m$KPIs\" WHERE kpi_name = 'Wide'",
     "100000000000000000000000000000000000001"),
    ("SELECT SUM(value) FROM \"m$KPIs\"", "100000000000000000000000000000000001233.56"),
    ("SELECT value * value FROM \"m$KPIs\" WHERE kpi_name = 'Wide'",
     "9999999999999999999999999999999999999800000000000000000000000000000000000001"),
    # Division and AVG round to PostgreSQL's chosen scale.
    ("SELECT target / 3 FROM \"m$KPIs\" WHERE kpi_name = 'Small'", "0.33333333333333333333"),
    ("SELECT value / 3 FROM \"m$KPIs\" WHERE kpi_name = 'Wide'", "33333333333333333333333333333333333333"),
    ("SELECT AVG(target) FROM \"m$KPIs\"", "1.3333333333333333"),
    # Bug-11722: NUMERIC(p,s) keeps values that fit p digits.
    ("SELECT CAST(value AS NUMERIC(6,2)) FROM \"m$KPIs\" WHERE kpi_name = 'Small'", "1234.56"),
    ("SELECT CAST(-99.994 AS NUMERIC(4,2)) FROM \"m$KPIs\" WHERE kpi_name = 'Small'", "-99.99"),
])
def test_scorecard_decimal_results_are_exact_beyond_38_digits(sql, expected):
    from decimal import Decimal

    rows = [["Wide", Decimal("9" * 38), Decimal(2)], ["Small", Decimal("1234.56"), Decimal(1)],
            ["Unit", Decimal(0), Decimal(1)]]
    out, error = _evaluate(sql, rows)
    assert error is None and out == [[Decimal(expected)]]
    assert str(out[0][0]) == expected


@pytest.mark.parametrize("sql,message", [
    # Bug-11718: past PostgreSQL's NUMERIC range is its error, never a rounded number.
    ("SELECT 1e200000 FROM \"m$KPIs\"", "value overflows numeric format"),  # Bug-11884: literal too.
    ("SELECT value * 10 FROM \"m$KPIs\"", "value overflows numeric format"),
    ("SELECT SUM(value) FROM \"m$KPIs\"", "value overflows numeric format"),
    # Bug-11722: NUMERIC(p,s) refuses a value wider than p digits, also after rounding.
    ("SELECT CAST(1234.56 AS NUMERIC(4,2)) FROM \"m$KPIs\"", "numeric field overflow"),
    ("SELECT CAST(99.995 AS NUMERIC(4,2)) FROM \"m$KPIs\"", "numeric field overflow"),
    ("SELECT CAST(-1 AS NUMERIC(2,2)) FROM \"m$KPIs\"", "numeric field overflow"),
    # Bug-11769: a zero divisor is PostgreSQL's error, never NULL.
    ("SELECT value / 0 FROM \"m$KPIs\"", "division by zero"),
    ("SELECT value % (target - 1) FROM \"m$KPIs\"", "division by zero"),
    ("SELECT 1 / 0 FROM \"m$KPIs\"", "division by zero"),
    ("SELECT 7 % (target - 1) FROM \"m$KPIs\"", "division by zero"),
])
def test_scorecard_numeric_overflow_raises_the_postgres_error(sql, message):
    from decimal import Decimal

    rows = [["Huge", Decimal("9" * 131072), Decimal(1)], ["Twin", Decimal("9" * 131072), Decimal(1)]]
    out, error = _evaluate(sql, rows)
    assert out == [] and error is not None and error.startswith(message)


@pytest.mark.parametrize("sql,expected", [
    # Bug-11719: an alias elsewhere in the statement never retypes a column.
    ("SELECT d.x FROM (SELECT kpi_name AS x FROM \"m$KPIs\") d "
     "WHERE EXISTS (SELECT value AS x FROM \"m$KPIs\") AND d.x = '1'", [["1"]]),
    ("SELECT d.x FROM (SELECT kpi_name AS x FROM \"m$KPIs\") d, "
     "(SELECT value AS x FROM \"m$KPIs\" WHERE kpi_name = '1') e WHERE d.x = '01'", [["01"]]),
    # A derived column named like a KPI column keeps its own type.
    ("SELECT d.value FROM (SELECT kpi_name AS value FROM \"m$KPIs\") d WHERE d.value = '01'", [["01"]]),
    ("SELECT d.kpi_name FROM (SELECT value AS kpi_name FROM \"m$KPIs\") d "
     "WHERE d.kpi_name = 2.50", [[2.5]]),
    # A correlated subquery reads the outer row's own column.
    ("SELECT kpi_name FROM \"m$KPIs\" k WHERE value = "
     "(SELECT MAX(j.value) FROM \"m$KPIs\" j WHERE j.kpi_name = k.kpi_name) ORDER BY kpi_name",
     [["01"], ["1"]]),
])
def test_scorecard_columns_are_typed_in_their_own_scope(sql, expected):
    from decimal import Decimal

    rows = [["01", Decimal("1"), Decimal(0)], ["1", Decimal("2.50"), Decimal(0)]]
    out, error = _evaluate(sql, rows)
    assert error is None and out == expected
    assert all(type(v) is (str if isinstance(e, str) else Decimal)
               for r, x in zip(out, expected) for v, e in zip(r, x))


def test_scorecard_statement_allocations_and_results_are_bounded(monkeypatch):
    """Bug-11721: one function call cannot build an oversized value, and the
    result is read under the system row and byte caps."""
    import shared.config.bootstrap as bootstrap

    rows = [[f"kpi{i}", i, 0] for i in range(20)]
    from shared.config.settings import get_settings

    monkeypatch.setattr(get_settings(), "KPI_STATEMENT_MAX_VALUE_BYTES", 2000)
    out, error = _evaluate("SELECT LENGTH(kpi_name || '" + "x" * 2000 + "') FROM \"m$KPIs\"", rows)
    assert out == [] and "KPI_STATEMENT_MAX_VALUE_BYTES" in error
    out, error = _evaluate("SELECT LENGTH(kpi_name || '" + "x" * 1000 + "') FROM \"m$KPIs\" LIMIT 1", rows)
    assert error is None and out == [[1004]]

    caps = {"result.max_rows": 100, "result.max_source_bytes": 10_000_000}
    monkeypatch.setattr(bootstrap, "system_snapshot_get", caps.__getitem__)
    out, error = _evaluate('SELECT a.kpi_name FROM "m$KPIs" a, "m$KPIs" b', rows)
    assert out == [] and "100 rows" in error
    caps.update({"result.max_rows": 1000, "result.max_source_bytes": 5_000})
    out, error = _evaluate("SELECT kpi_name || '" + "x" * 1000 + "' FROM \"m$KPIs\"", rows)
    assert out == [] and "5000 bytes" in error
    out, error = _evaluate('SELECT COUNT(*) FROM "m$KPIs" a, "m$KPIs" b', rows)
    assert error is None and out == [[400]]


@pytest.mark.parametrize("sql,expected,kind", [
    ('SELECT 2147483647 + 0 AS x FROM "m$KPIs" LIMIT 1', 2147483647, "int4"),
    ('SELECT 7 - 2 AS x FROM "m$KPIs" LIMIT 1', 5, "int4"),
    ('SELECT 7 * 2 AS x FROM "m$KPIs" LIMIT 1', 14, "int4"),
    ('SELECT 3000000000 AS x FROM "m$KPIs" LIMIT 1', 3000000000, "int8"),
    ('SELECT CAST(\'3000000000\' AS BIGINT) AS x FROM "m$KPIs" LIMIT 1', 3000000000, "int8"),
    ('SELECT 2147483647::BIGINT + 1 AS x FROM "m$KPIs" LIMIT 1', 2147483648, "int8"),
    ('SELECT 7 / 2 AS x FROM "m$KPIs" LIMIT 1', 3, "int4"),
    ('SELECT COUNT(*) AS x FROM "m$KPIs"', 2, "int8"),
    ('SELECT SUM(status) AS x FROM "m$KPIs"', 3, "int8"),
    ('SELECT SUM(CAST(status AS BIGINT)) AS x FROM "m$KPIs"', D("3"), "numeric"),
])
def test_scorecard_integer_width_results_match_postgres(sql, expected, kind):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    columns, rows, error = evaluate_kpi_query(
        sql, [{"name": "status", "data_type": "int4"}], [[1], [2]],
    )
    assert error is None and rows == [[expected]]
    assert columns == [{"name": "x", "type": kind}]


@pytest.mark.parametrize("sql", [
    'SELECT 2147483647 + 1 FROM "m$KPIs"',
    'SELECT 2147483647 * 2 FROM "m$KPIs"',
    'SELECT CAST(-2147483648 AS INTEGER) / -1 FROM "m$KPIs"',
])
def test_scorecard_int4_arithmetic_overflow_matches_postgres(sql):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    _, rows, error = evaluate_kpi_query(sql, ["status"], [[1]])
    assert rows == [] and error is not None and "integer out of range" in error


@pytest.mark.parametrize("sql, expected, kind", [
    ('SELECT CAST(2147483647 AS INTEGER) + CAST(1 AS BIGINT) AS x FROM "m$KPIs"', 2147483648, "int8"),
    ('SELECT CAST(2147483647 AS BIGINT) + 1 AS x FROM "m$KPIs"', 2147483648, "int8"),
    ('SELECT CAST(2147483647 AS BIGINT) + 1 + 1 AS x FROM "m$KPIs"', 2147483649, "int8"),
])
def test_scorecard_integer_cast_width_survives_lowering(sql, expected, kind):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    columns, rows, error = evaluate_kpi_query(sql, [{"name": "status", "data_type": "int4"}], [[1]])
    assert error is None and rows == [[expected]]
    assert columns == [{"name": "x", "type": kind}]


@pytest.mark.parametrize("sql,expected,kind", [
    ('SELECT CAST(16777217 AS REAL) + CAST(1 AS REAL) AS x FROM "m$KPIs"', 16777216.0, "float4"),
    ('SELECT CAST(16777216 AS REAL) + CAST(1 AS REAL) + CAST(1 AS REAL) AS x FROM "m$KPIs"', 16777216.0, "float4"),
    ('SELECT CASE WHEN TRUE THEN CAST(16777217 AS REAL) + CAST(1 AS REAL) ELSE 0 END AS x FROM "m$KPIs"', 16777216.0, "float4"),
])
def test_scorecard_real_arithmetic_rounds_at_float4_boundaries(sql, expected, kind):
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    columns, rows, error = evaluate_kpi_query(sql, [{"name": "status", "data_type": "int4"}], [[1]])
    assert error is None and rows == [[expected]]
    assert columns == [{"name": "x", "type": kind}]


def test_scorecard_real_sum_and_avg_keep_postgres_result_types():
    from shared.semantic.kpi_rowset import evaluate_kpi_query

    source = [{"name": "v", "data_type": "real"}]
    rows = [[16777216.0], [1.0], [1.0]]
    sum_columns, sum_rows, sum_error = evaluate_kpi_query(
        'SELECT SUM(v) AS x FROM "m$KPIs"', source, rows,
    )
    avg_columns, avg_rows, avg_error = evaluate_kpi_query(
        'SELECT AVG(v) AS x FROM "m$KPIs"', source, rows,
    )
    assert sum_error is None and sum_rows == [[16777216.0]]
    assert sum_columns == [{"name": "x", "type": "float4"}]
    assert avg_error is None and avg_rows == [[5592406.0]]
    assert avg_columns == [{"name": "x", "type": "float8"}]
