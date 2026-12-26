"""Known answers and typed refusals at the PostgreSQL render boundary."""
from __future__ import annotations

import operator
import re
import sqlite3
from contextlib import closing
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from fnmatch import fnmatchcase
from types import SimpleNamespace

import pytest
import sqlglot
from sqlglot import exp

from src.ir.logical_query import SemanticBindingError
from src.rewrite.dialects import _translate_raw_sql, _transpile_to_dialect
from src.semantic.binder import _validate_complex_sql_columns


def _raise_error(reason):
    raise ValueError(reason)


def _strict_float_casts(node):
    # SQLite accepts invalid numeric strings. Keep the target's strict
    # conversion when executing the rendered error arm locally.
    if isinstance(node, exp.Cast) and isinstance(node.this, exp.Case):
        return exp.Anonymous(this="STRICT_FLOAT", expressions=[node.this.copy()])
    return node


def _exact_round(value, digits):
    """A source's exact decimal ROUND, half away from zero, of a value SQLite holds as text or binary64."""
    if value is None:
        return None
    return float(Decimal(str(value)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def _exact_comparisons(node):
    """Compare as a source's DECIMAL does: SQLite's binary64 cannot tell 30-digit neighbours apart."""
    if not isinstance(node, (exp.LT, exp.GT)):
        return node

    def operand(value):
        if value.is_number:
            return exp.Literal.string(value.sql())
        return _exact_decimal_text(value) or value.transform(_exact_comparisons)

    return exp.Anonymous(this=f"EXACT_{node.key.upper()}", expressions=[operand(node.this), operand(node.expression)])


def _exact_decimal_text(value):
    """The digits of a typed exact decimal literal, which SQLite would read as binary64."""
    if isinstance(value, exp.Cast) and value.this.is_string and value.to.is_type("decimal", "bigdecimal"):
        return value.this.copy()
    return None


def _exact_comparison(compare):
    return lambda left, right: None if left is None or right is None else compare(
        Decimal(str(left)), Decimal(str(right)),
    )


def _float_comparison(compare):
    return lambda left, right: None if left is None or right is None else compare(float(left), float(right))


def _bigquery_numeric(node):
    """Evaluate rendered BigQuery numerics in SQLite with BigQuery's types.

    NUMERIC and BIGNUMERIC values stay exact as text. An untyped decimal literal is FLOAT64,
    and comparing an exact value with it compares both as FLOAT64.
    """
    if isinstance(node, exp.Cast) and node.to.is_type("bigdecimal") and not node.this.is_string:
        return node.this.transform(_bigquery_numeric)
    if isinstance(node, exp.Round):
        return exp.Anonymous(this="EXACT_ROUND", expressions=[
            node.this.transform(_bigquery_numeric), node.args["decimals"].copy(),
        ])
    if not isinstance(node, (exp.LT, exp.GT)):
        return node
    operands = (node.this, node.expression)
    kind = "FLOAT" if any(value.is_number and not value.is_int for value in operands) else "EXACT"

    def operand(value):
        if value.is_number:
            return exp.Literal.string(value.sql())
        return _exact_decimal_text(value) or value.transform(_bigquery_numeric)

    return exp.Anonymous(this=f"{kind}_{node.key.upper()}", expressions=[operand(value) for value in operands])


@pytest.mark.parametrize("dialect", ["bigquery", "redshift", "snowflake", "spark", "tsql"])
def test_target_logarithm_preserves_the_implicit_and_explicit_bases(dialect):
    output = _transpile_to_dialect("SELECT log(1000), log(2, 64), ln(1000)", dialect)
    tree = sqlglot.parse_one(output, read=dialect)
    if dialect == "redshift":
        with closing(sqlite3.connect(":memory:")) as db:
            db.create_function("log", 2, _raise_error)
            assert db.execute(tree.sql(dialect="sqlite")).fetchone() == pytest.approx(
                (3, 6, float(Decimal(1000).ln())),
            )
        return
    projections = tree.expressions
    common, custom, natural = projections
    assert common.this.to_py() == 10 and common.expression.to_py() == 1000
    assert custom.this.to_py() == 2 and custom.expression.to_py() == 64
    if isinstance(natural, exp.Log):
        assert natural.expression is None and natural.this.to_py() == 1000
    else:
        assert isinstance(natural, exp.Ln) and natural.this.to_py() == 1000


def test_sql_server_refuses_a_noninteger_logarithm_base():
    with pytest.raises(SemanticBindingError, match="supported integer literal"):
        _transpile_to_dialect("SELECT log(2.5, 1000)", "tsql")


@pytest.mark.parametrize("dialect", ["redshift", "snowflake", "spark", "tsql"])
@pytest.mark.parametrize("kind", ["DECIMAL(38, 20)", "DECIMAL"])
def test_log_of_any_decimal_column_or_literal_is_within_the_accepted_error(dialect, kind):
    """Binary64 LOG stays within 0.0001 of PostgreSQL's numeric LOG (owner decision #66).

    A decimal cast that rounds its argument rounds it as PostgreSQL's cast does, and one that
    overflows its type fails. Covers Bug-16762, Bug-17357, Bug-17417 and Bug-17427.
    """
    literals = ("1.000000000000001", "CAST('1.000000000000001' AS NUMERIC)",
                "CAST(0.999999999999999 AS DECIMAL(38, 15))", "CAST(1.23456 AS NUMERIC(5,4))",
                "CAST(1.235 AS NUMERIC(4,2))", "CAST(1.2349999 AS NUMERIC(8,2))")
    schema = {"inputs": {"amount": kind, "price": "DECIMAL(12, 4)"}}
    output = _translate_raw_sql(
        "SELECT log(amount), log(CAST(price AS NUMERIC(12,2))), "
        f"{', '.join(f'log({literal})' for literal in literals)} FROM inputs",
        dialect, schema=schema,
    )
    overflow = _translate_raw_sql("SELECT log(CAST(price AS NUMERIC(5,2))) FROM inputs", dialect, schema=schema)
    rows = [("1.00000000000000000001", "1.2346"), ("0.99999999999999999999", "1.2350"),
            ("0.125", "1.2349"), ("12345678901234567.89012345678901234567", "99999999.9999")]
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("raise_error", 1, _raise_error)
        db.create_function("strict_float", 1, float)
        db.create_function("round", 2, _exact_round)
        # Text storage keeps every digit; the rendered cast rounds it to binary64 as the source does.
        db.execute("CREATE TABLE inputs(amount TEXT, price TEXT)")
        db.executemany("INSERT INTO inputs VALUES (?, ?)", [*rows, (None, None)])
        results = db.execute(sqlglot.parse_one(output, read=dialect).sql(dialect="sqlite")).fetchall()
        compiled_overflow = sqlglot.parse_one(overflow, read=dialect).transform(_strict_float_casts).sql(
            dialect="sqlite",
        )
        # Every row inside NUMERIC(5,2) after rounding, then one that rounds outside it.
        db.execute("DELETE FROM inputs WHERE price = '99999999.9999'")
        narrowed = [row[0] for row in db.execute(compiled_overflow).fetchall()]
        db.execute("INSERT INTO inputs VALUES (NULL, '999.995')")
        with pytest.raises(sqlite3.OperationalError, match="user-defined function raised"):
            db.execute(compiled_overflow).fetchall()

    def rounded(price):
        return Decimal(price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    assert narrowed[:3] == pytest.approx([float(rounded(price).log10()) for _, price in rows[:3]], rel=0, abs=1e-4)
    assert narrowed[3] is None
    exact = [float(Decimal(text).log10()) for text in (
        "1.000000000000001", "1.000000000000001", "0.999999999999999", "1.2346", "1.24", "1.23")]
    for row, (amount, price) in zip(results, rows, strict=False):
        expected = (float(Decimal(amount).log10()), float(rounded(price).log10()), *exact)
        assert row == pytest.approx(expected, rel=0, abs=1e-4)
    assert results[-1][:2] == (None, None) and list(results[-1][2:]) == pytest.approx(exact, rel=0, abs=1e-4)
    with pytest.raises(SemanticBindingError, match="out-of-range numeric cast literal"):
        _translate_raw_sql("SELECT log(CAST(99999.5 AS NUMERIC(5,0))) FROM inputs", dialect, schema=schema)

    # NUMERIC(30, s) bounds hold more digits than the default 28-digit decimal context.
    wide = {"inputs": {"whole": "DECIMAL(31, 0)", "tenths": "DECIMAL(31, 1)"}}
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("raise_error", 1, _raise_error)
        db.create_function("strict_float", 1, float)
        db.create_function("exact_lt", 2, _exact_comparison(operator.lt))
        db.create_function("exact_gt", 2, _exact_comparison(operator.gt))
        db.execute("CREATE TABLE inputs(whole TEXT, tenths TEXT)")

        def wide_log(column, scale, value):
            rendered = _translate_raw_sql(
                f"SELECT log(CAST({column} AS NUMERIC(30,{scale}))) FROM inputs", dialect, schema=wide,
            )
            compiled = sqlglot.parse_one(rendered, read=dialect).transform(_strict_float_casts).transform(
                _exact_comparisons,
            ).sql(dialect="sqlite")
            db.execute("DELETE FROM inputs")
            db.execute(f"INSERT INTO inputs({column}) VALUES (?)", (value,))
            return db.execute(compiled).fetchone()[0]

        largest = "9" * 30
        assert wide_log("whole", 0, largest) == pytest.approx(float(Decimal(largest).log10()), rel=0, abs=1e-4)
        assert wide_log("whole", 0, None) is None
        assert wide_log("tenths", 1, None) is None
        for column, scale, value in (("whole", 0, str(10**30)), ("tenths", 1, str(10**29))):
            with pytest.raises(sqlite3.OperationalError, match="user-defined function raised"):
                wide_log(column, scale, value)


@pytest.mark.parametrize("dialect", ["redshift", "snowflake", "spark", "tsql"])
def test_log_lowering_preserves_supported_decimal_values(dialect):
    exact_near_one = "1.0000000000000002220446049250313080847263336181640625"
    output = _translate_raw_sql(
        "SELECT log(amount), log(2, CAST(amount AS NUMERIC(38,4))), "
        f"log(CAST('{exact_near_one}' AS numeric)) FROM inputs",
        dialect,
        schema={"inputs": {"amount": "DECIMAL(12, 4)"}},
    )
    # Re-read the target SQL so swapping the base or choosing a natural
    # logarithm changes the answer. SQLite evaluates the binary64 lowering.
    compiled = sqlglot.parse_one(output, read=dialect).sql(dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("raise_error", 1, _raise_error)
        db.execute("CREATE TABLE inputs(amount DECIMAL(12, 4))")
        db.execute("INSERT INTO inputs VALUES (0.125), (25.6001), (0.9999), (1.0001), (1), (NULL)")
        rows = db.execute(compiled).fetchall()
    for row, text in zip(rows[:-1], ("0.125", "25.6001", "0.9999", "1.0001", "1"), strict=True):
        amount = Decimal(text)
        expected = float(amount.log10()), float(amount.ln() / Decimal(2).ln())
        assert row[:2] == pytest.approx(expected, rel=5e-13, abs=0)
    assert rows[-1][:2] == (None, None)
    assert rows[0][2] == pytest.approx(float(Decimal(exact_near_one).log10()), rel=5e-13, abs=0)


@pytest.mark.parametrize(("expression", "null_row", "expected", "bad_rows", "message"), [
    ("LOG(amount)", (1, None), float(Decimal(8).log10()), [(2, 0), (2, -5)], "cannot take logarithm"),
    ("LOG(base, amount)", (None, 0), 3, [(1, 8)], "division by zero"),
])
def test_spark_log_aborts_aggregation_on_out_of_domain_values(expression, null_row, expected, bad_rows, message):
    output = _translate_raw_sql(
        f"SELECT SUM({expression}) FROM inputs", "spark",
        schema={"inputs": {"base": "DECIMAL(12, 4)", "amount": "DECIMAL(12, 4)"}},
    )
    compiled = sqlglot.parse_one(output, read="spark").sql(dialect="sqlite")

    def raise_error(reason):
        errors.append(reason)
        _raise_error(reason)

    errors = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("raise_error", 1, raise_error)
        db.execute("CREATE TABLE inputs(base DECIMAL(12, 3), amount DECIMAL(12, 4))")
        db.executemany("INSERT INTO inputs VALUES (?, ?)", [(2, 8), (1, None), null_row])
        assert db.execute(compiled).fetchone() == pytest.approx((expected,))
        for row in bad_rows:
            db.execute("INSERT INTO inputs VALUES (?, ?)", row)
            with pytest.raises(sqlite3.OperationalError, match="user-defined function raised"):
                db.execute(compiled).fetchone()
            assert message in errors.pop()
            db.execute("DELETE FROM inputs WHERE rowid = last_insert_rowid()")


def test_spark_log_checks_integer_cast_rounding_overflow_and_nulls():
    schema = {"inputs": {"id": "INT", "amount": "DECIMAL(12, 2)", "base": "INT"}}
    output = _translate_raw_sql(
        "SELECT LOG(CAST(amount AS INTEGER)), LOG(CAST(amount AS INTEGER), 64), "
        "LOG(CAST(1.6 AS INTEGER)) FROM inputs ORDER BY id",
        "spark", schema=schema,
    )
    compiled = sqlglot.parse_one(output, read="spark").sql(dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("raise_error", 1, _raise_error)
        db.execute("CREATE TABLE inputs(id INT, amount DECIMAL(12, 2), base INT)")
        db.execute("INSERT INTO inputs VALUES (1, 1.6, 2), (2, NULL, 2)")
        rounded, missing = db.execute(compiled).fetchall()
        expected = float(Decimal(2).log10())
        assert rounded == pytest.approx((expected, 6, expected), rel=5e-13, abs=0)
        assert missing[:2] == (None, None)

        db.execute("INSERT INTO inputs VALUES (3, 2147483647.50, NULL)")
        for base, raises in [("base", True), ("NULL", False)]:
            sql = _translate_raw_sql(
                f"SELECT SUM(LOG({base}, CAST(amount AS INTEGER))) FROM inputs", "spark", schema=schema,
            )
            compiled = sqlglot.parse_one(sql, read="spark").sql(dialect="sqlite")
            if raises:
                with pytest.raises(sqlite3.OperationalError, match="user-defined function raised"):
                    db.execute(compiled).fetchone()
            else:
                assert db.execute(compiled).fetchone() == (None,)


@pytest.mark.parametrize(("dialect", "kind"), [
    ("tsql", "DECIMAL(12, 2)"),
    ("redshift", "DECIMAL(12, 2)"),
    ("bigquery", "DECIMAL(12, 2)"),
    ("snowflake", "DECIMAL(12, 2)"),
    ("bigquery", "INTEGER"),
    ("snowflake", "INTEGER"),
])
def test_log_preserves_rounding_and_aborts_on_an_out_of_range_integer_cast(dialect, kind):
    output = _translate_raw_sql(
        "SELECT SUM(LOG(CAST(amount AS INTEGER))), LOG(CAST(1.6 AS INTEGER)) FROM inputs",
        dialect, schema={"inputs": {"amount": kind}},
    )

    compiled = sqlglot.parse_one(output, read=dialect).transform(_strict_float_casts).sql(dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("error", 1, _raise_error)
        db.create_function("strict_float", 1, float)
        if dialect == "redshift":
            db.create_function("log", 2, _raise_error)
        db.execute(f"CREATE TABLE inputs(amount {kind})")
        values = (1.6, 2.5, 2147483647.49) if kind.startswith("DECIMAL") else (2, 3, 2147483647)
        db.executemany("INSERT INTO inputs VALUES (?)", [(value,) for value in (*values, None)])
        expected = sum(float(Decimal(value).log10()) for value in (2, 3, 2147483647))
        assert db.execute(compiled).fetchone() == pytest.approx((expected, float(Decimal(2).log10())))
        overflows = (2147483647.50, -2147483648.50, 3000000000) if kind.startswith("DECIMAL") else (3000000000,)
        for value in overflows:
            db.execute("INSERT INTO inputs VALUES (?)", (value,))
            with pytest.raises(sqlite3.OperationalError, match="user-defined function raised"):
                db.execute(compiled).fetchone()
            db.execute("DELETE FROM inputs WHERE rowid = last_insert_rowid()")


@pytest.mark.parametrize("dialect", ["tsql", "redshift", "bigquery", "snowflake", "spark"])
@pytest.mark.parametrize(("expression", "kind"), [
    ("LOG(CAST(amount AS INTEGER))", "TEXT"),
    ("LOG(CAST(CAST(amount AS INTEGER) AS DOUBLE PRECISION))", "DECIMAL(12, 2)"),
])
def test_log_refuses_integer_casts_with_unproven_semantics(dialect, expression, kind):
    with pytest.raises(SemanticBindingError, match="unproven.*integer cast"):
        _translate_raw_sql(f"SELECT {expression} FROM inputs", dialect, schema={"inputs": {"amount": kind}})


@pytest.mark.parametrize("dialect", ["redshift", "snowflake", "spark"])
def test_log_admits_a_base_near_one_only_within_the_accepted_error(dialect):
    """A base near 1 is judged with the operand's range against the accepted error 0.0001 (Bug-16762, Bug-17356)."""
    schema = {"inputs": {"step": "DECIMAL(12, 6)", "amount": "DECIMAL(12, 4)"}}
    output = _translate_raw_sql("SELECT log(1.00009, amount) FROM inputs", dialect, schema=schema)
    values = ("0.0001", "100", "99999999.9999")
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("raise_error", 1, _raise_error)
        db.execute("CREATE TABLE inputs(amount TEXT)")
        db.executemany("INSERT INTO inputs VALUES (?)", [(value,) for value in values])
        rows = db.execute(sqlglot.parse_one(output, read=dialect).sql(dialect="sqlite")).fetchall()
    with localcontext(Context(prec=50)):
        expected = [float(Decimal(value).ln() / Decimal("1.00009").ln()) for value in values]
    assert [row[0] for row in rows] == pytest.approx(expected, rel=0, abs=1e-4)
    # A base that rounds to 1, or so near 1 that the operand's rounding moves the result too far.
    for expression in ("log(1.00000000000000001, 1.00000000000000003)", "log(1.000001, amount)", "log(step, amount)"):
        with pytest.raises(SemanticBindingError, match="unproven numeric precision for its base"):
            _translate_raw_sql(f"SELECT {expression} FROM inputs", dialect, schema=schema)


def test_bigquery_log_widens_numeric_columns_and_preserves_an_exact_base():
    """Decimal arguments and a narrowing cast's overflow limit stay exact on BigQuery (Bug-16762, Bug-17427)."""
    output = _translate_raw_sql(
        "SELECT log(CAST('1.000000001' AS NUMERIC), CAST(amount AS NUMERIC(38,9))) FROM inputs",
        "bigquery",
        schema={"inputs": {"amount": "NUMERIC"}},
    )
    logarithm = sqlglot.parse_one(output, read="bigquery").find(exp.Log)
    assert logarithm.this.to.is_type("bigdecimal")
    assert Decimal(logarithm.this.this.to_py()) == Decimal("1.000000001")
    assert logarithm.expression.to.is_type("bigdecimal")
    assert logarithm.expression.this.name == "amount"
    # BIGNUMERIC holds every value of a BIGNUMERIC operand column, whatever its scale.
    output = _translate_raw_sql(
        "SELECT log(10, amount) FROM inputs", "bigquery", schema={"inputs": {"amount": "BIGNUMERIC"}},
    )
    operand = sqlglot.parse_one(output, read="bigquery").find(exp.Log).expression
    assert operand.to.is_type("bigdecimal") and operand.this.name == "amount"
    # Both arguments reach BIGNUMERIC exactly, so the source's logarithm is exactly 1.
    output = _translate_raw_sql(
        "SELECT log(1.0000000001, 1.0000000001) FROM inputs", "bigquery", schema={"inputs": {"amount": "BIGNUMERIC"}},
    )
    logarithm = sqlglot.parse_one(output, read="bigquery").find(exp.Log)
    for argument in (logarithm.this, logarithm.expression):
        assert argument.to.is_type("bigdecimal") and Decimal(argument.this.to_py()) == Decimal("1.0000000001")

    # A narrowing cast that overflows fails on every row, also inside an aggregate.
    schema = {"inputs": {"amount": "DECIMAL(22, 2)"}}
    narrowed = _translate_raw_sql("SELECT log(CAST(amount AS NUMERIC(20,2))) FROM inputs", "bigquery", schema=schema)
    total = _translate_raw_sql("SELECT sum(log(CAST(amount AS NUMERIC(20,2)))) FROM inputs", "bigquery", schema=schema)
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("error", 1, _raise_error)
        db.create_function("exact_round", 2, lambda value, digits: None if value is None else str(
            Decimal(str(value)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP),
        ))
        # LOG of a value that is not positive is outside these cases; it reads as NULL here.
        db.create_function("log", 2, lambda base, value: None if value is None or Decimal(str(value)) <= 0 else float(
            Decimal(str(value)).log10() / Decimal(str(base)).log10(),
        ))
        for name, compare in (("lt", operator.lt), ("gt", operator.gt)):
            db.create_function(f"exact_{name}", 2, _exact_comparison(compare))
            db.create_function(f"float_{name}", 2, _float_comparison(compare))
        db.execute("CREATE TABLE inputs(amount TEXT)")

        def evaluate(sql, *amounts):
            db.execute("DELETE FROM inputs")
            db.executemany("INSERT INTO inputs VALUES (?)", [(amount,) for amount in amounts])
            compiled = sqlglot.parse_one(sql, read="bigquery").transform(_bigquery_numeric).sql(dialect="sqlite")
            return [row[0] for row in db.execute(compiled).fetchall()]

        largest = "999999999999999999.99"
        accepted = evaluate(narrowed, largest, f"-{largest}", None)
        assert accepted[0] == pytest.approx(float(Decimal(largest).log10()), rel=0, abs=1e-4)
        assert accepted[1:] == [None, None]
        for sql in (narrowed, total):
            for overflowing in ("1000000000000000000.00", "-1000000000000000000.00"):
                with pytest.raises(sqlite3.OperationalError, match="user-defined function raised"):
                    evaluate(sql, largest, overflowing, None)


@pytest.mark.parametrize("expression, part", [
    ("log(amount, 100)", "base"),
    ("log(1.000000000000000001, 100)", "base"),
])
def test_bigquery_log_refuses_values_outside_the_proven_decimal_range(expression, part):
    with pytest.raises(SemanticBindingError, match=f"unproven numeric precision for its {part}"):
        _translate_raw_sql(
            f"SELECT {expression} FROM inputs", "bigquery",
            schema={"inputs": {"amount": "BIGNUMERIC"}},
        )


@pytest.mark.parametrize("dialect", ["bigquery", "redshift", "snowflake", "spark"])
def test_concat_skips_nulls_keeps_empty_strings_and_writes_values_as_text(dialect):
    output = _transpile_to_dialect(
        "SELECT concat('A', ' ', middle, ' ', 'B'), concat(middle, NULL), concat('n=', qty, '') "
        "FROM (SELECT CAST(NULL AS varchar) AS middle, 5 AS qty) AS names",
        dialect,
    )
    compiled = sqlglot.parse_one(output, read=dialect).sql(dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as db:
        assert db.execute(compiled).fetchone() == ("A  B", "", "n=5")


def _run_sql_server_concat(sql: str, rows: list[tuple]) -> list[tuple]:
    """Run rendered SQL Server CONCAT in SQLite as SQL Server evaluates it.

    NULL arguments are skipped, and without a MAX-typed argument the result is
    cut to 8,000 characters.
    """
    tree = sqlglot.parse_one(sql, read="tsql")
    for literal in list(tree.find_all(exp.National)):
        literal.replace(exp.Literal.string(literal.this))
    for call in reversed(list(tree.find_all(exp.Concat))):
        unbounded = any(isinstance(arg, exp.Cast) and arg.to.sql(dialect="tsql").upper().endswith("(MAX)")
                        for arg in call.expressions)
        call.replace(exp.Anonymous(this="TSQL_CONCAT", expressions=[
            exp.Literal.number(int(unbounded)), *[arg.copy() for arg in call.expressions],
        ]))
    compiled = tree.transform(
        lambda node: node.this if isinstance(node, exp.Cast) and node.to.this in exp.DataType.TEXT_TYPES else node,
    ).sql(dialect="sqlite")

    def concat(unbounded, *args):
        text = "".join(str(arg) for arg in args if arg is not None)
        return text if unbounded else text[:8000]

    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("TSQL_CONCAT", -1, concat)
        db.execute("CREATE TABLE inputs(id INTEGER, a TEXT, b TEXT, c TEXT, n INTEGER)")
        db.executemany("INSERT INTO inputs VALUES (?, ?, ?, ?, ?)", rows)
        return db.execute(compiled).fetchall()


def test_sql_server_concat_keeps_long_text_and_skips_nulls():
    output = _translate_raw_sql(
        "SELECT concat(a, b), concat(a, NULL, ''), concat(c, 'é'), concat(NULL), concat(n, '-') "
        "FROM inputs ORDER BY id",
        "tsql", schema={"inputs": {"id": "INT", "a": "VARCHAR(5000)", "b": "VARCHAR(5000)",
                                   "c": "TEXT", "n": "INT"}},
    )
    rows = [(1, "A" * 5000, "B" * 5000, "ü", None), (2, None, "", None, 7)]
    assert _run_sql_server_concat(output, rows) == [
        ("A" * 5000 + "B" * 5000, "A" * 5000, "üé", "", "-"),
        ("", "", "é", "", "7-"),
    ]


def _utf16(text: str) -> bytes:
    return text.encode("utf-16-le", "surrogatepass")


def _run_sql_server_text(sql: str, rows: list[tuple], *, supplementary_collation: bool = False) -> list[tuple]:
    """Run rendered SQL Server text casts in SQLite as a Western code-page database does.

    A CHAR or VARCHAR value and a string literal without N keep only code page 1252
    characters; the others become '?'. NCHAR(n) and NVARCHAR(n) keep n UTF-16 code units,
    so a character outside the Basic Multilingual Plane takes two, and NCHAR and CHAR pad
    with spaces. LEFT and LEN count code units, or characters under an explicit COLLATE
    or when the database collation is supplementary-aware; LEN ignores trailing spaces
    and DATALENGTH counts bytes. The parser's own TEXT wrapper changes nothing, + joins
    text and REPLICATE repeats it.
    """
    def code_page(text):
        return "".join(char if char.encode("cp1252", "ignore") else "?" for char in text)

    def units(text, size):
        # A cut inside a surrogate pair leaves half a character, shown as U+FFFD.
        return _utf16(text)[:2 * size].decode("utf-16-le", "replace")

    def tsql_text(value, national, size, fixed):
        if value is None:
            return None
        text = str(value) if national else code_page(str(value))
        if size >= 0:
            text = units(text, size) if national else text[:size]
            pad = size - (len(_utf16(text)) // 2 if national else len(text))
            text += " " * pad if fixed else ""
        return text

    def left(text, size, by_character):
        if text is None or size is None:
            return None
        return text[:size] if by_character else units(text, size)

    def length(text, by_character):
        if text is None:
            return None
        text = text.rstrip(" ")
        return len(text) if by_character else len(_utf16(text)) // 2

    tree = sqlglot.parse_one(sql, read="tsql")
    for literal in list(tree.find_all(exp.Literal)):
        if literal.is_string:
            literal.replace(exp.Anonymous(this="CODE_PAGE", expressions=[literal.copy()]))
    for literal in list(tree.find_all(exp.National)):
        literal.replace(exp.Literal.string(literal.this))
    types = exp.DataType.Type
    for cast in reversed(list(tree.find_all(exp.Cast))):
        kind = cast.to
        if kind.this not in (types.CHAR, types.VARCHAR, types.NCHAR, types.NVARCHAR):
            if kind.this == types.TEXT:
                cast.replace(cast.this.copy())
            continue
        params = kind.expressions
        length_param = params[0].this if params else exp.Literal.number(30)
        size = int(length_param.this) if isinstance(length_param, exp.Literal) else -1
        cast.replace(exp.Anonymous(this="TSQL_TEXT", expressions=[
            cast.this.copy(), exp.Literal.number(int(kind.this in (types.NCHAR, types.NVARCHAR))),
            exp.Literal.number(size), exp.Literal.number(int(kind.this in (types.CHAR, types.NCHAR))),
        ]))

    def by_character(node):
        explicit = isinstance(node.unnest(), exp.Collate)
        return exp.Literal.number(int(explicit or supplementary_collation))

    for node in reversed(list(tree.walk())):
        if isinstance(node, exp.Left):
            node.replace(exp.Anonymous(this="TSQL_LEFT", expressions=[
                node.this.copy(), node.expression.copy(), by_character(node.this),
            ]))
        elif isinstance(node, exp.Length):
            node.replace(exp.Anonymous(this="TSQL_LEN", expressions=[node.this.copy(), by_character(node.this)]))
    # Innermost first: replacing an outer node copies the nodes inside it.
    for collate in reversed(list(tree.find_all(exp.Collate))):
        collate.replace(collate.this.copy())
    for add in reversed(list(tree.find_all(exp.Add))):
        add.replace(exp.DPipe(this=add.this.copy(), expression=add.expression.copy()))
    for repeat in reversed(list(tree.find_all(exp.Repeat))):
        repeat.replace(exp.Anonymous(this="TSQL_REPLICATE", expressions=[repeat.this.copy(), repeat.args["times"].copy()]))
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("TSQL_REPLICATE", 2, lambda text, count: None if text is None else text * count)
        db.create_function("CODE_PAGE", 1, code_page)
        db.create_function("TSQL_TEXT", 4, tsql_text)
        db.create_function("TSQL_LEFT", 3, left)
        db.create_function("TSQL_LEN", 2, length)
        db.create_function("DATALENGTH", 1, lambda text: None if text is None else len(_utf16(text)))
        db.execute("CREATE TABLE inputs(id INTEGER, label TEXT)")
        db.executemany("INSERT INTO inputs VALUES (?, ?)", rows)
        return db.execute(tree.sql(dialect="sqlite")).fetchall()


@pytest.mark.parametrize("supplementary_collation", [False, True])
def test_sql_server_text_casts_keep_unicode_and_postgresql_lengths(supplementary_collation):
    """Text casts on SQL Server return what PostgreSQL returns, Unicode and its character lengths included.

    Covers Bug-16751, Bug-17354 and Bug-17401: bounded casts count characters, not UTF-16 code units, under
    either database collation.
    """
    casts = [("text", None), ("varchar", None), ("varchar", 1), ("varchar", 2), ("varchar", 3),
             ("char", 2), ("char", 4), ("char", None), ("varchar", 4001), ("char", 4001),
             ("varchar", 5000), ("char", 5000)]

    def postgres(value, kind, size):
        if value is None or kind in ("text", "varchar") and size is None:
            return value
        size = size or 1
        return value[:size].ljust(size) if kind == "char" else value[:size]

    output = _translate_raw_sql(
        "SELECT " + ", ".join(f"CAST(label AS {kind}{f'({size})' if size else ''})" for kind, size in casts)
        + ", label::varchar(3), CAST('漢字😀' AS text) FROM inputs ORDER BY id",
        "tsql", schema={"inputs": {"id": "INT", "label": "TEXT"}},
    )
    values = ["漢字ab", "x" * 40, "", None, "y" * 6000, "😀X", "😀", "a😀b😀c  ", "😀" * 4001 + "z", "😀" * 10]
    rows = _run_sql_server_text(
        output, list(enumerate(values)), supplementary_collation=supplementary_collation,
    )
    assert rows == [
        (*(postgres(value, kind, size) for kind, size in casts), postgres(value, "varchar", 3), "漢字😀")
        for value in values
    ]
    # The value is read more than once, so it must not change between reads.
    with pytest.raises(SemanticBindingError, match="changes on each evaluation"):
        _translate_raw_sql(
            "SELECT CAST(label || random() AS varchar(3)) FROM inputs", "tsql", schema={"inputs": {"label": "TEXT"}},
        )


def _run_extrema(sql: str, rows: list[tuple], dialect: str = "snowflake") -> list[tuple]:
    """Run rendered Snowflake or Spark extrema in SQLite as that source evaluates them.

    Snowflake's NULL-skipping extrema ignore NULL arguments and give a non-numeric result
    the type of their first argument, so a DATE first truncates the result to a date
    and a text first compares every argument as text.
    A zone-free timestamp first drops the offset of a later timestamp with time zone.
    Otherwise those convert to the UTC session time zone. Spark's extrema skip NULLs and
    compare every argument as text when any argument is text. A text literal compared
    with a numeric extremum is read as a number.
    """
    from sqlglot.optimizer.annotate_types import annotate_types
    from sqlglot.optimizer.qualify import qualify

    schema = {"inputs": {"id": "INT", "d": "DATE", "t": "TIMESTAMP", "n": "INT", "z": "TIMESTAMPTZ",
                         "m": "DECIMAL(10, 2)"}}
    tree = sqlglot.parse_one(sql, read=dialect)
    for identifier in tree.find_all(exp.Identifier):
        # The rendered SQL quotes lowercase names; the simulated schema uses the same names unquoted.
        identifier.set("quoted", False)
    tree = qualify(tree, schema=schema, dialect=dialect)
    tree = annotate_types(tree, schema=schema, dialect=dialect)
    for call in reversed(list(tree.find_all(exp.Greatest, exp.Least))):
        assert dialect != "snowflake" or call.args.get("ignore_nulls")
        args = [arg.copy() for arg in call.iter_expressions()]
        zone_free_first = args[0].type is not None and args[0].type.is_type("timestamp", "timestampntz")
        for index, arg in enumerate(args):
            if arg.type is not None and arg.type.is_type("timestamptz", "timestampltz"):
                args[index] = (
                    exp.Substring(this=arg, start=exp.Literal.number(1), length=exp.Literal.number(19))
                    if zone_free_first else exp.Anonymous(this="DATETIME", expressions=[arg])
                )
        first = args[0].type
        texts = [arg.type is not None and arg.type.is_type(*exp.DataType.TEXT_TYPES) for arg in args]
        if texts[0] if dialect == "snowflake" else any(texts):
            args = [arg if text else exp.cast(arg, "TEXT") for arg, text in zip(args, texts)]
            first = exp.DataType.build("TEXT")
        name = "GREATEST_IGNORE_NULLS" if isinstance(call, exp.Greatest) else "LEAST_IGNORE_NULLS"
        lowered = exp.Anonymous(this=name, expressions=args)
        if first is not None and first.is_type("date"):
            lowered = exp.Anonymous(this="DATE", expressions=[lowered])
        call.replace(lowered)
        if first is not None and first.is_type(*exp.DataType.NUMERIC_TYPES) and isinstance(
            lowered.parent, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE),
        ):
            for key in ("this", "expression"):
                operand = lowered.parent.args[key]
                if isinstance(operand, exp.Literal) and operand.is_string:
                    operand.replace(exp.cast(operand.copy(), "DOUBLE"))

    def temporal_cast(node):
        if isinstance(node, exp.Cast) and node.to.this in exp.DataType.TEMPORAL_TYPES:
            return exp.Anonymous(this="DATE" if node.to.is_type("date") else "DATETIME", expressions=[node.this])
        return node

    compiled = tree.transform(temporal_cast).sql(dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("GREATEST_IGNORE_NULLS", -1, lambda *a: max((v for v in a if v is not None), default=None))
        db.create_function("LEAST_IGNORE_NULLS", -1, lambda *a: min((v for v in a if v is not None), default=None))
        db.execute("CREATE TABLE inputs(id INTEGER, d TEXT, t TEXT, n INTEGER, z TEXT, m REAL)")
        db.executemany("INSERT INTO inputs VALUES (?, ?, ?, ?, ?, ?)", [row + (None,) * (6 - len(row)) for row in rows])
        return db.execute(compiled).fetchall()


def test_snowflake_extrema_skip_nulls_at_the_common_temporal_type():
    """A DATE argument promotes to timestamp whichever argument comes first."""
    noon_half = "CAST('2026-12-06 15:30:00' AS TIMESTAMP)"
    schema = {"inputs": {"id": "INT", "d": "DATE", "t": "TIMESTAMP", "n": "INT", "z": "TIMESTAMPTZ"}}
    rows = [
        (1, "2026-12-06", "2026-12-06 15:30:00", 1, "2026-12-06 15:30:00+00:00"),
        (2, "2026-12-07", "2026-12-06 15:30:00", None, "2026-12-06 17:30:00+02:00"),
    ]
    output = _translate_raw_sql(
        f"SELECT greatest(CAST(NULL AS DATE), {noon_half}), greatest({noon_half}, CAST(NULL AS DATE)), "
        f"least(CAST(NULL AS DATE), {noon_half}), least({noon_half}, CAST(NULL AS DATE)), "
        "greatest(d, t), least(d, t), greatest(CAST(NULL AS DATE), CAST(NULL AS TIMESTAMP)), "
        "greatest(n, NULL, 3) FROM inputs ORDER BY id",
        "snowflake", schema=schema,
    )
    assert _run_extrema(output, rows) == [
        ("2026-12-06 15:30:00",) * 4 + ("2026-12-06 15:30:00", "2026-12-06 00:00:00", None, 3),
        ("2026-12-06 15:30:00",) * 4 + ("2026-12-07 00:00:00", "2026-12-06 15:30:00", None, 3),
    ]
    predicate = _translate_raw_sql(
        "SELECT id FROM inputs WHERE greatest(d, t) > CAST('2026-12-06 12:00:00' AS TIMESTAMP) ORDER BY id",
        "snowflake", schema=schema,
    )
    assert _run_extrema(predicate, rows) == [(1,), (2,)]
    # The same with a timestamp with time zone, read in the UTC session.
    zoned_half = "CAST('2026-12-06 15:30:00+00:00' AS TIMESTAMPTZ)"
    zoned = _translate_raw_sql(
        f"SELECT greatest(CAST(NULL AS DATE), {zoned_half}), greatest({zoned_half}, CAST(NULL AS DATE)), "
        f"least(CAST(NULL AS DATE), {zoned_half}), least({zoned_half}, CAST(NULL AS DATE)), "
        "greatest(d, z), greatest(z, d), least(d, z), least(z, d), "
        "greatest(t, z), greatest(z, t) FROM inputs ORDER BY id",
        "snowflake", schema=schema,
    )
    assert _run_extrema(zoned, rows) == [
        ("2026-12-06 15:30:00",) * 6 + ("2026-12-06 00:00:00",) * 2 + ("2026-12-06 15:30:00",) * 2,
        ("2026-12-06 15:30:00",) * 4 + ("2026-12-07 00:00:00",) * 2 + ("2026-12-06 15:30:00",) * 4,
    ]
    zoned_predicate = _translate_raw_sql(
        f"SELECT id FROM inputs WHERE greatest(CAST(NULL AS DATE), z) = {zoned_half} "
        f"AND least(d, z) = {zoned_half} ORDER BY id",
        "snowflake", schema=schema,
    )
    assert _run_extrema(zoned_predicate, rows) == [(2,)]


@pytest.mark.parametrize("dialect", ["snowflake", "spark"])
def test_extrema_give_untyped_literals_the_common_numeric_type(dialect):
    """An untyped literal takes the numeric type of the typed arguments, in any position."""
    schema = {"inputs": {"id": "INT", "n": "INT", "m": "DECIMAL(10, 2)"}}
    rows = [(1, None, None, 2, None, 2.5), (2, None, None, 20, None, 20.25), (3, None, None, None, None, None)]
    output = _translate_raw_sql(
        "SELECT id, greatest('10', n, NULL), least('10', n, NULL), greatest(n, NULL, '10'), least(n, '10'), "
        "greatest('10.5', m), least(m, NULL, '10.5'), greatest(NULL, n) FROM inputs ORDER BY id",
        dialect, schema=schema,
    )
    result = _run_extrema(output, rows, dialect)
    assert result == [
        (1, 10, 2, 10, 2, 10.5, 2.5, 2),
        (2, 20, 10, 20, 10, 20.25, 10.5, 20),
        (3, 10, 10, 10, 10, 10.5, 10.5, None),
    ]
    assert [type(value) for value in result[0]] == [int] * 5 + [float] * 2 + [int]
    predicate = _translate_raw_sql(
        "SELECT id FROM inputs WHERE greatest('10', n, NULL) = '10' ORDER BY id", dialect, schema=schema,
    )
    assert _run_extrema(predicate, rows, dialect) == [(1,), (3,)]
    with pytest.raises(SemanticBindingError, match="'10.5', which is not a valid integer"):
        _translate_raw_sql("SELECT greatest(n, '10.5') FROM inputs", dialect, schema=schema)


def _run_bigquery_logarithms(sql: str, rows: list[tuple]) -> list[tuple]:
    """Run rendered BigQuery LN in SQLite with BigQuery's operand types.

    The rows hold exact decimals as text. LN(BIGNUMERIC) keeps 38 decimal places,
    LN(NUMERIC) keeps nine, and a FLOAT64 operand is binary64.
    """
    import math
    from decimal import Context, localcontext

    def bignumeric_cast(node):
        if isinstance(node, exp.Cast) and node.to.is_type("bigdecimal"):
            return exp.Anonymous(this="BIGNUMERIC", expressions=[node.this])
        return node

    def natural_log(value):
        if value is None or isinstance(value, (int, float)):
            return None if value is None else math.log(value)
        wide = value.startswith("bignumeric:")
        with localcontext(Context(prec=100)):
            exact = Decimal(value.removeprefix("bignumeric:")).ln()
            return float(exact.quantize(Decimal(1).scaleb(-38 if wide else -9)))

    compiled = sqlglot.parse_one(sql, read="bigquery").transform(bignumeric_cast).sql(dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("BIGNUMERIC", 1, lambda v: None if v is None else f"bignumeric:{v}")
        db.create_function("LN", 1, natural_log)
        db.execute("CREATE TABLE inputs(id INTEGER, x TEXT)")
        db.executemany("INSERT INTO inputs VALUES (?, ?)", rows)
        return db.execute(compiled).fetchall()


@pytest.mark.parametrize("kind", ["NUMERIC(38, 18)", "BIGNUMERIC"])
def test_bigquery_natural_logarithm_keeps_exact_decimals_near_one(kind):
    schema = {"inputs": {"id": "INT", "x": kind}}
    rows = [(1, "1.000000000000000001"), (2, "1.000000000000000000"), (3, "0.999999999999999999"), (4, None)]
    output = _translate_raw_sql(
        "SELECT ln(x), ln(x) * 1000000000000000000, ln(1.000000000000000001) * 1000000000000000000 "
        "FROM inputs ORDER BY id",
        "bigquery", schema=schema,
    )
    values = _run_bigquery_logarithms(output, rows)
    assert [row[0] for row in values] == [
        pytest.approx(1e-18, rel=1e-6), 0, pytest.approx(-1e-18, rel=1e-6), None,
    ]
    assert [row[1] for row in values] == [pytest.approx(1, abs=1e-4), 0, pytest.approx(-1, abs=1e-4), None]
    assert [row[2] for row in values] == [pytest.approx(1, abs=1e-4)] * 4
    predicate = _translate_raw_sql("SELECT id FROM inputs WHERE ln(x) > 0", "bigquery", schema=schema)
    assert _run_bigquery_logarithms(predicate, rows) == [(1,)]
    # Decimal literals keep every place BIGNUMERIC holds, on both sides of 20 places.
    literals = _translate_raw_sql(
        "SELECT ln(1.000000000000000000001), ln(0.999999999999999999999), "
        "ln(1.00000000000000000001) * 100000000000 * 1000000000, "
        "ln(1.000000000000000000001) * 1000000000000 * 1000000000, "
        "ln(0.99999999999999999999) * 100000000000 * 1000000000, "
        "ln(0.999999999999999999999) * 1000000000000 * 1000000000, ln(1), ln(NULL) "
        "FROM inputs WHERE id = 1",
        "bigquery", schema=schema,
    )
    assert _run_bigquery_logarithms(literals, rows) == [(
        pytest.approx(1e-21, rel=1e-6), pytest.approx(-1e-21, rel=1e-6),
        pytest.approx(1, abs=1e-4), pytest.approx(1, abs=1e-4),
        pytest.approx(-1, abs=1e-4), pytest.approx(-1, abs=1e-4), 0, None,
    )]
    signs = _translate_raw_sql(
        "SELECT id FROM inputs WHERE ln(1.000000000000000000001) > 0 AND ln(0.999999999999999999999) < 0 "
        "AND ln(1) = 0 ORDER BY id",
        "bigquery", schema=schema,
    )
    assert _run_bigquery_logarithms(signs, rows) == [(1,), (2,), (3,), (4,)]
    # An operand of unknown type keeps BigQuery's own LN rather than failing the query.
    native = _translate_raw_sql("SELECT ln(y) FROM inputs", "bigquery", schema=schema)
    assert sqlglot.parse_one(native, read="bigquery").find(exp.Ln).this.unnest().name.lower() == "y"


def test_sql_server_random_draws_per_row():
    output = _transpile_to_dialect("SELECT random() FROM t", "tsql")
    (draw,) = sqlglot.parse_one(output, read="tsql").find_all(exp.Rand)
    assert draw.this is not None and draw.this.find(exp.Uuid) is not None


@pytest.mark.parametrize("dialect", ["bigquery", "redshift", "snowflake", "tsql"])
def test_target_refuses_concat_ws_if_it_cannot_skip_null_parts(dialect):
    with pytest.raises(SemanticBindingError, match="CONCAT_WS"):
        _transpile_to_dialect("SELECT concat_ws('-', 'A', NULL, '', 'B')", dialect)


def test_bigquery_extrema_skip_nulls_and_keep_all_null_results():
    output = _transpile_to_dialect(
        "SELECT greatest(2, CAST(NULL AS integer), 4), least(2, NULL, 4), "
        "greatest(CAST(NULL AS integer), NULL)", "bigquery",
    )
    compiled = sqlglot.parse_one(output, read="bigquery").sql(dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as db:
        assert db.execute(compiled).fetchone() == (4, 2, None)


def test_bigquery_temporal_extrema_compare_dates_at_civil_midnight():
    output = _translate_raw_sql(
        "SELECT GREATEST(d, t), LEAST(t, d) FROM inputs ORDER BY id", "bigquery",
        schema={"inputs": {"d": "DATE", "t": "DATETIME", "id": "INT"}},
    )

    def sqlite_datetime(node):
        if isinstance(node, exp.Cast) and node.to.is_type("datetime", "timestamp", "timestampntz"):
            return exp.Anonymous(this="DATETIME", expressions=[node.this.copy()])
        return node

    compiled = sqlglot.parse_one(output, read="bigquery").transform(sqlite_datetime).sql(dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE inputs(id INTEGER, d TEXT, t TEXT)")
        db.executemany("INSERT INTO inputs VALUES (?, ?, ?)", [
            (1, "2025-01-02", "2025-01-02 00:00:01"),
            (2, "2025-01-02", "2025-01-01 23:59:59"),
            (3, "2025-01-02", None),
            (4, None, "2025-01-02 00:00:01"),
            (5, None, None),
        ])
        assert db.execute(compiled).fetchall() == [
            ("2025-01-02 00:00:01", "2025-01-02 00:00:00"),
            ("2025-01-02 00:00:00", "2025-01-01 23:59:59"),
            ("2025-01-02 00:00:00", "2025-01-02 00:00:00"),
            ("2025-01-02 00:00:01", "2025-01-02 00:00:01"),
            (None, None),
        ]


@pytest.mark.parametrize("kind", ["TIME", "INT"])
def test_snowflake_extrema_without_a_common_type_use_snowflake_rules(kind):
    output = _translate_raw_sql(
        "SELECT GREATEST(d, t) FROM inputs", "snowflake", schema={"inputs": {"d": "DATE", "t": kind}},
    )
    call = sqlglot.parse_one(output, read="snowflake").find(exp.Greatest)
    assert call.args.get("ignore_nulls")
    assert [arg.unnest().name.lower() for arg in call.iter_expressions()] == ["d", "t"]


@pytest.mark.parametrize("dialect, kind", [
    ("bigquery", "TIMESTAMP"), ("bigquery", "TIME"), ("bigquery", "INT"),
])
def test_temporal_extrema_refuse_without_a_common_type(dialect, kind):
    with pytest.raises(SemanticBindingError, match="common temporal type"):
        _translate_raw_sql(
            "SELECT GREATEST(d, t) FROM inputs", dialect,
            schema={"inputs": {"d": "DATE", "t": kind}},
        )


@pytest.mark.parametrize("function", ["least", "greatest"])
@pytest.mark.parametrize("collation", ["", ' COLLATE pg_catalog."en-US-x-icu"'])
def test_bigquery_refuses_text_extrema_without_equivalent_collation(function, collation):
    with pytest.raises(SemanticBindingError, match="collation"):
        _transpile_to_dialect(f"SELECT {function}('a'{collation}, NULL, 'Z')", "bigquery")


def test_bigquery_extrema_use_explicit_code_point_order_and_skip_nulls():
    canonical = (
        "SELECT LEAST(a COLLATE pg_catalog.ucs_basic, NULL, b), "
        "GREATEST(a COLLATE pg_catalog.ucs_basic, NULL, b) FROM inputs ORDER BY id"
    )
    query = SimpleNamespace(raw_query=canonical, input_dialect="postgres")
    _validate_complex_sql_columns(query, SimpleNamespace(slug="inputs"), {"a", "b", "id"})
    output = _translate_raw_sql(
        canonical, "bigquery", schema={"inputs": {"id": "INT", "a": "TEXT", "b": "TEXT"}},
    )
    # Evaluate BigQuery's collation removal with SQLite's BINARY comparison.
    # The input columns deliberately use case-insensitive ordering.
    compiled = sqlglot.parse_one(output, read="bigquery").transform(_sqlite_binary_collation).sql(dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE inputs(id INT, a TEXT COLLATE NOCASE, b TEXT COLLATE NOCASE)")
        db.execute("INSERT INTO inputs VALUES (1, 'a', 'Z'), (2, NULL, 'Z'), (3, NULL, NULL)")
        assert db.execute(compiled).fetchall() == [("Z", "a"), ("Z", "Z"), (None, None)]


def _sqlite_binary_collation(node):
    if isinstance(node, exp.Collate) and node.expression.to_py() == "":
        return exp.Collate(this=node.this.copy(), expression=exp.var("BINARY"))
    if isinstance(node, exp.Anonymous) and node.name.upper() == "COLLATE" and node.expressions[1].to_py() == "":
        return exp.Collate(this=node.expressions[0].copy(), expression=exp.var("BINARY"))
    return node


@pytest.mark.parametrize("function", ["LEAST", "GREATEST"])
def test_bigquery_single_text_extremum_keeps_value_and_binary_comparison(function):
    extremum = f"{function}(a COLLATE pg_catalog.ucs_basic)"
    sql = _translate_raw_sql(
        f"SELECT {extremum}, ({extremum}) < b, b = {extremum} FROM inputs ORDER BY id",
        "bigquery", schema={"inputs": {"id": "INT", "a": "TEXT", "b": "TEXT"}},
    )
    tree = sqlglot.parse_one(sql, read="bigquery").transform(_sqlite_binary_collation)
    # In BigQuery an uncollated operand inherits a peer's non-empty collation.
    # Both operands must be explicitly stripped for the comparison to stay binary.
    for comparison in tree.expressions[1:]:
        assert all(isinstance(arg.unnest(), exp.Collate) for arg in comparison.iter_expressions())
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE inputs(id INT, a TEXT COLLATE NOCASE, b TEXT COLLATE NOCASE)")
        db.execute("INSERT INTO inputs VALUES (1, 'a', 'Z'), (2, 'a', 'A'), (3, NULL, 'Z')")
        assert db.execute(tree.sql(dialect="sqlite")).fetchall() == [
            ("a", 0, 0), ("a", 0, 0), (None, None, None),
        ]


def test_bigquery_refuses_single_text_extremum_when_collation_would_be_lost():
    with pytest.raises(SemanticBindingError, match="collation"):
        _transpile_to_dialect(
            "WITH chosen AS (SELECT LEAST('a' COLLATE pg_catalog.ucs_basic) AS letter) "
            "SELECT letter < 'Z' FROM chosen", "bigquery",
        )


def test_bigquery_refuses_least_with_a_different_nan_order():
    with pytest.raises(SemanticBindingError, match="non-floating arguments"):
        _transpile_to_dialect("SELECT least(CAST('NaN' AS DOUBLE PRECISION), 1)", "bigquery")


def test_snowflake_boolean_tests_preserve_all_three_truth_values():
    output = _transpile_to_dialect(
        "SELECT flag IS TRUE, flag IS FALSE, flag IS NOT TRUE, flag IS NOT FALSE "
        "FROM (SELECT TRUE AS flag UNION ALL SELECT FALSE UNION ALL SELECT NULL) AS flags",
        "snowflake",
    )
    with closing(sqlite3.connect(":memory:")) as db:
        assert db.execute(output).fetchall() == [(1, 0, 0, 1), (0, 1, 1, 0), (0, 0, 1, 1)]


def test_snowflake_like_keeps_default_and_explicit_escapes():
    output = _transpile_to_dialect(
        r"SELECT value FROM t WHERE value LIKE '100\%' AND value NOT LIKE '100!_' ESCAPE '!'",
        "snowflake",
    )
    compiled = sqlglot.parse_one(output, read="snowflake").sql(dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE t (value TEXT)")
        db.executemany("INSERT INTO t VALUES (?)", [("100%",), ("100_",), ("100\\x",)])
        assert db.execute(compiled).fetchall() == [("100%",)]


def _matches_tsql_like(value, pattern):
    # fnmatch supports bracket classes. Translate SQL wildcards only outside
    # those classes so the rendered pattern can run in the unit suite.
    glob = re.sub(r"\[[^\]]+\]|[%_]", lambda m: {"%": "*", "_": "?"}.get(m[0], m[0]), pattern)
    return fnmatchcase(value, glob)


@pytest.mark.parametrize(("predicate", "values", "expected"), [
    ("value LIKE '[AB]'", ["[AB]", "[ab]", "[AB] ", "A", "B"], ["[AB]"]),
    (r"value LIKE '\\\[AB]\%'",
     [r"\[AB]%", r"\[AB]x", r"\A%", "[AB]%"], [r"\[AB]%"]),
    (r"value LIKE '![_!]!%' ESCAPE '!'",
     ["[x]%", "[_]%", "[xy]%", "[x]z"], ["[x]%", "[_]%"]),
    (r"value LIKE '\[AB]%' ESCAPE ''",
     [r"\[AB]", r"\[AB]x", "[AB]", r"\A"], [r"\[AB]", r"\[AB]x"]),
    # A guided "contains" filter whose text came from a bound parameter.
    (r"""value LIKE CONCAT('%', REPLACE(REPLACE(REPLACE('5%_\[a]', '\', '\\'), '%', '\%'), '_', '\_'), '%') ESCAPE '\'""",
     [r"x 5%_\[a] y", r"5%_\[A]", r"5ab\[a]", r"5%_\a", "5%_[a]"], [r"x 5%_\[a] y"]),
])
def test_sql_server_like_matches_postgres_literal_patterns(predicate, values, expected):
    sql = _transpile_to_dialect(f"SELECT value FROM items WHERE {predicate}", "tsql")
    tree = sqlglot.parse_one(sql, read="tsql")
    assert tree.find(exp.Escape) is None
    pattern = tree.find(exp.Like).expression.this
    assert [value for value in values if _matches_tsql_like(value, pattern)] == expected


def test_sql_server_like_matches_only_permitted_rows_in_a_policy():
    from shared.security.predicate_compiler import CompiledPredicate
    from src.routing.router import _inject_security_where

    policy = CompiledPredicate(
        sql_expression="code LIKE '[AB]' AND allowed = 1",
        active_rule_ids=("policy",),
        security_dimension_columns=("code", "allowed"),
        security_column_owners=(("code", "items"), ("allowed", "items")),
        compile_connector="postgresql",
    )
    sql = _inject_security_where("SELECT id FROM items", policy, dialect="tsql")
    query = sqlglot.parse_one(sql, read="tsql")
    predicate = query.find(exp.Like)
    operand = predicate.this
    if isinstance(operand, exp.Collate):
        operand = operand.this
    if isinstance(operand, exp.Cast):
        operand = operand.this
    predicate.replace(exp.Anonymous(this="target_like", expressions=[
        operand.copy(), exp.Literal.string(predicate.expression.this),
    ]))
    with closing(sqlite3.connect(":memory:")) as db:
        db.create_function("target_like", 2, _matches_tsql_like)
        db.execute("CREATE TABLE items(id INTEGER, code TEXT, allowed INTEGER)")
        db.executemany("INSERT INTO items VALUES (?, ?, ?)", [
            (1, "[AB]", 1), (2, "A", 1), (3, "B", 1), (4, "[AB]", 0),
        ])
        assert db.execute(query.sql(dialect="sqlite")).fetchall() == [(1,)]


@pytest.mark.parametrize(("predicate", "message"), [
    ("value LIKE pattern", "dynamic pattern and an active escape"),
    ("value LIKE pattern ESCAPE '!'", "dynamic pattern and an active escape"),
    ("value LIKE '[AB]' ESCAPE '!!'", "literal escape"),
    (r"value LIKE 'abc\'", "ending in its escape character"),
    ("value COLLATE pg_catalog.ucs_basic LIKE '[AB]'", "explicit PostgreSQL collation"),
    ("value ILIKE '[AB]'", "locale-dependent case folding"),
    ("'😀' LIKE '_'", "supplementary Unicode"),
])
def test_sql_server_like_refuses_unproven_patterns_and_comparisons(predicate, message):
    with pytest.raises(SemanticBindingError, match=message):
        _translate_raw_sql(f"SELECT value FROM items WHERE {predicate}", "tsql")


def test_sql_server_like_refuses_expression_valued_escape():
    from src.rewrite.dialects import render_expression_for_dialect

    predicate = exp.Escape(
        this=exp.Like(this=exp.column("value"), expression=exp.Literal.string("!%")),
        expression=exp.column("separator"),
    )
    with pytest.raises(SemanticBindingError, match="literal escape"):
        render_expression_for_dialect(predicate, "tsql")


@pytest.mark.parametrize("dialect", ["bigquery", "spark", "tsql"])
def test_subtracting_dates_uses_day_difference_and_preserves_operand_order(dialect):
    schema = {"t": {"end_date": "DATE", "start_date": "DATE", "a": "INT", "b": "INT"}}
    output = _translate_raw_sql("SELECT end_date - start_date, a - b FROM t", dialect, schema=schema)
    difference, numeric = sqlglot.parse_one(output, read=dialect).expressions
    assert isinstance(difference, exp.DateDiff)
    assert difference.this.find(exp.Column).name == "end_date"
    assert difference.expression.find(exp.Column).name == "start_date"
    assert difference.unit is None or difference.unit.name.upper() == "DAY"
    assert isinstance(numeric, exp.Sub)


@pytest.mark.parametrize("dialect", ["bigquery", "redshift", "snowflake", "spark", "tsql"])
def test_target_division_refuses_an_unproven_exact_truncated_quotient(dialect):
    with pytest.raises(SemanticBindingError, match="exact truncated quotient"):
        _transpile_to_dialect("SELECT div(-9007199254740993, 2)", dialect)
