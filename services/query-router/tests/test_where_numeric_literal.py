"""Bug-5462: WHERE filters on INTEGER-keyed dimensions must emit NUMERIC
literals, not string literals.

A BI client (Excel / Power BI / any XMLA client) renders a slicer member key
as a quoted string, e.g. ``"d_year" = '1999'``. When the target column is
INTEGER/NUMERIC, BigQuery rejects the comparison:

    400 No matching signature for operator = for argument types: INT64, STRING

The fix renders the filter literal according to the resolved column data type:
numeric columns get a bare numeric literal (``= 1999``), text columns keep the
string literal (``= 'Shoes'``). This is dialect-neutral — the predicate is
assembled as PostgreSQL-canonical and transpiled via sqlglot, so it is correct
for BigQuery, Postgres, and every other target.

This module covers the raw ``_qualify_where`` path inside
``_build_where_clause`` (taken when the WHERE has predicates that the IR's
LogicalFilter cannot represent, e.g. an OR). The extracted-filter path
(``_render_condition`` / ``_render_value``) is covered in
``test_query_rewriter.py``.
"""
from __future__ import annotations

import types

import pytest
import sqlglot
from sqlglot import exp

from src.rewrite import source_sql as S
from src.ir.logical_query import SemanticBindingError


def _make_bound_query(raw_query: str):
    lq = types.SimpleNamespace(
        has_unresolvable_where=True,
        input_dialect="postgres",
        raw_query=raw_query,
    )
    return types.SimpleNamespace(logical_query=lq, resolved_measures=[])


def _phys_expr_factory(mapping: dict[str, str]):
    def _get_phys_expr(name: str, *, pg_canonical: bool = False):
        return mapping.get(name)
    return _get_phys_expr


def _col_type_factory(mapping: dict[str, str]):
    def _get_col_type(name: str):
        return mapping.get(name)
    return _get_col_type


def _build(raw_query, *, dims, phys, ctypes):
    return S._build_where_clause(
        "SELECT x FROM t",
        _make_bound_query(raw_query),
        dimensions_by_name={d: object() for d in dims},
        _order_measures=[],
        field_expr_by_name={},
        filter_col_type_by_name={},
        _get_phys_expr=_phys_expr_factory(phys),
        _get_col_type=_col_type_factory(ctypes),
    )


def test_raw_where_integer_dim_emits_numeric_literal():
    # Double-quoted value (member key) is parsed as a Column on the value side;
    # the OR forces the raw-WHERE preservation path.
    out = _build(
        'SELECT x FROM t WHERE ("d_year" = "1999") OR ("d_year" = "2000")',
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "= 1999" in where
    assert "= 2000" in where
    assert "'1999'" not in where


def test_raw_where_integer_dim_transpiles_for_bigquery():
    out = _build(
        'SELECT x FROM t WHERE ("d_year" = "1999") OR ("d_year" = "2000")',
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    bq = sqlglot.transpile(where, read="postgres", write="bigquery")[0]
    assert "= 1999" in bq
    assert "'1999'" not in bq
    assert "`dt`.`d_year`" in bq


def test_raw_where_string_dim_keeps_string_literal():
    out = _build(
        'SELECT x FROM t WHERE ("i_category" = "Shoes") OR ("i_category" = "Boots")',
        dims=["i_category"],
        phys={"i_category": '"it"."i_category"'},
        ctypes={"i_category": "STRING"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "'Shoes'" in where
    assert "'Boots'" in where


def test_raw_where_phys_name_fallback_resolves_type():
    """When the semantic name (``year``) differs from the physical column name
    (``d_year``): the raw path rewrites the field side to the physical name
    before the value side is visited, so the col_type resolver is queried with
    the PHYSICAL name. The numeric type must still resolve so the literal stays
    numeric. (This exercises the real physical-name fallback, not the
    semantic-name lookup.)"""
    out = S._build_where_clause(
        "SELECT x FROM t",
        _make_bound_query(
            'SELECT x FROM t WHERE ("year" = "1999") OR ("year" = "2000")'
        ),
        dimensions_by_name={"year": object()},  # semantic name
        _order_measures=[],
        field_expr_by_name={},
        filter_col_type_by_name={},
        # _get_phys_expr maps semantic 'year' -> physical 'd_year' column.
        _get_phys_expr=_phys_expr_factory({"year": '"dt"."d_year"'}),
        # col-type resolver knows the PHYSICAL name only (post-rewrite lookup).
        _get_col_type=_col_type_factory({"d_year": "INT64"}),
    )
    where = out.split(" WHERE ", 1)[1]
    assert "= 1999" in where
    assert "'1999'" not in where


def test_raw_where_non_numeric_value_against_numeric_col_fails_loud():
    """A non-numeric member key against a numeric column must fail loud, not
    silently corrupt the predicate."""
    with pytest.raises(SemanticBindingError):
        _build(
            'SELECT x FROM t WHERE ("d_year" = "abc") OR ("d_year" = "2000")',
            dims=["d_year"],
            phys={"d_year": '"dt"."d_year"'},
            ctypes={"d_year": "INT64"},
        )


def test_raw_where_in_list_integer_dim_numeric():
    out = _build(
        'SELECT x FROM t WHERE "d_year" IN ("1999", "2000") OR "d_year" = "2001"',
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "1999" in where and "'1999'" not in where
    assert "2000" in where and "'2000'" not in where


# ---------------------------------------------------------------------------
# Bug-5538 (Codex findings 2 & 3): genuine SQL string literals ('1999') — not
# double-quoted member-key Columns — in OR / IN / subselect shapes must ALSO be
# re-typed to numeric literals against an INTEGER column. These are the Excel
# set / multi-member slicer and subselect filter forms reported as failing.
# ---------------------------------------------------------------------------


def test_raw_where_string_literal_eq_integer_dim_numeric():
    """`d_year = '1999'` (a real string literal) against INT64 → bare 1999."""
    out = _build(
        "SELECT x FROM t WHERE \"d_year\" = '1999' OR \"d_year\" = '2000'",
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "= 1999" in where
    assert "= 2000" in where
    assert "'1999'" not in where and "'2000'" not in where


def test_raw_where_string_literal_in_list_integer_dim_numeric():
    """Excel set/multi-member slicer: `IN ('1999','2000')` against INT64."""
    out = _build(
        "SELECT x FROM t WHERE \"d_year\" IN ('1999', '2000') OR \"d_year\" = '2001'",
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "IN (1999, 2000)" in where
    assert "= 2001" in where
    assert "'1999'" not in where and "'2000'" not in where and "'2001'" not in where


def test_raw_where_string_literal_in_list_transpiles_for_bigquery():
    out = _build(
        "SELECT x FROM t WHERE \"d_year\" IN ('1999', '2000') OR \"d_year\" = '2001'",
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    bq = sqlglot.transpile(where, read="postgres", write="bigquery")[0]
    assert "IN (1999, 2000)" in bq
    assert "'1999'" not in bq
    assert "`dt`.`d_year`" in bq


def test_raw_where_string_literal_in_list_string_dim_unchanged():
    """A text column keeps quoted string members (must not regress)."""
    out = _build(
        "SELECT x FROM t WHERE \"i_category\" IN ('Shoes', 'Boots') OR \"i_category\" = 'Hats'",
        dims=["i_category"],
        phys={"i_category": '"it"."i_category"'},
        ctypes={"i_category": "STRING"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "'Shoes'" in where and "'Boots'" in where and "'Hats'" in where


@pytest.mark.parametrize(("col_type", "first", "last"), [
    ("STRING", "'0'", "'1999'"), ("INT64", "0", "1999"),
])
def test_a_long_list_is_rebuilt_once_and_not_member_by_member(monkeypatch, col_type, first, last):
    """Bug-19502: replacing members one at a time relinks the whole list each
    time, so a list with a blank member stopped the service for minutes."""
    replaced = []
    set_part = exp.In.set

    def counted(self, key, value, *args, **kwargs):
        if key == "expressions":
            replaced.append(value)
        return set_part(self, key, value, *args, **kwargs)

    monkeypatch.setattr(exp.In, "set", counted)
    members = ", ".join(f"'{n}'" for n in range(2000))
    out = _build(
        f'SELECT x FROM t WHERE "code" IN ({members}) OR "code" IS NULL',
        dims=["code"], phys={"code": '"dt"."code"'}, ctypes={"code": col_type},
    )
    where = sqlglot.parse_one(out, read="postgres").args["where"].this
    kept = where.find(exp.In)
    assert kept.this.sql() == '"dt"."code"'
    assert len(kept.expressions) == 2000
    assert (kept.expressions[0].sql(), kept.expressions[-1].sql()) == (first, last)
    assert where.find(exp.Is).sql() == '"dt"."code" IS NULL'
    assert len(replaced) <= 2


def test_raw_where_subselect_literal_projection_integer_dim_numeric():
    """Subselect filter form: `d_year IN (SELECT '1999')` inherits the outer
    INTEGER column type — the projected member becomes a numeric literal."""
    out = _build(
        "SELECT x FROM t WHERE \"d_year\" IN (SELECT '1999') OR \"d_year\" = '2000'",
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "SELECT 1999" in where
    assert "= 2000" in where
    assert "'1999'" not in where and "'2000'" not in where


def test_raw_where_string_literal_non_numeric_against_integer_fails_loud():
    """A non-numeric string literal against an integer column fails loud — no
    string literal for INT64, no bare token, no injection surface."""
    with pytest.raises(SemanticBindingError):
        _build(
            "SELECT x FROM t WHERE \"d_year\" = 'abc' OR \"d_year\" = '2000'",
            dims=["d_year"],
            phys={"d_year": '"dt"."d_year"'},
            ctypes={"d_year": "INT64"},
        )


def test_raw_where_string_literal_in_member_non_numeric_fails_loud():
    with pytest.raises(SemanticBindingError):
        _build(
            "SELECT x FROM t WHERE \"d_year\" IN ('1999', '1; DROP TABLE t') OR \"d_year\" = '2000'",
            dims=["d_year"],
            phys={"d_year": '"dt"."d_year"'},
            ctypes={"d_year": "INT64"},
        )


# ---------------------------------------------------------------------------
# Bug-5538 (Codex round-2 finding 2): a NON-string (numeric / dialect-parsed)
# RHS literal against a known numeric column must ALSO clear the strict
# ``value_is_numeric_literal`` validator — not only string literals. A
# non-conforming bare token (scientific, padded, hex) fails loud; a genuine
# integer renders bare.
# ---------------------------------------------------------------------------


def test_raw_where_numeric_literal_scientific_against_integer_fails_loud():
    """`d_year = 1e9` parses as a non-string numeric literal; against INT64 it
    must fail loud rather than pass a bare ``1e9`` token through."""
    with pytest.raises(SemanticBindingError):
        _build(
            'SELECT x FROM t WHERE "d_year" = 1e9 OR "d_year" = 2000',
            dims=["d_year"],
            phys={"d_year": '"dt"."d_year"'},
            ctypes={"d_year": "INT64"},
        )


def test_raw_where_numeric_literal_genuine_integer_renders_bare():
    """A genuine non-string integer literal against INT64 stays a bare numeric
    literal (rebuilt canonically) — no regression for already-numeric RHS."""
    out = _build(
        'SELECT x FROM t WHERE "d_year" = 1999 OR "d_year" = 2000',
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "= 1999" in where and "= 2000" in where
    assert "'1999'" not in where


@pytest.mark.parametrize(
    "predicate, expected",
    [
        ("amount > 1e5", ["high"]),
        ("amount > CAST(100000 AS NUMERIC)", ["high"]),
        ("amount IN (1, NULL)", ["one"]),
    ],
)
def test_valid_numeric_sql_uses_preserved_ast_with_null_semantics(predicate, expected):
    import sqlite3
    from src.parsing.sql_parser import parse_sql_to_ir

    source_sql = f"SELECT x FROM t WHERE {predicate}"
    parsed = parse_sql_to_ir(source_sql, "model")
    assert parsed.has_unresolvable_where is True
    rendered = _build(
        source_sql, dims=["amount"],
        phys={"amount": '"t"."amount"'},
        ctypes={"amount": "NUMERIC"},
    )
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE t (x TEXT, amount NUMERIC)")
        connection.executemany(
            "INSERT INTO t VALUES (?, ?)",
            [("one", 1), ("low", 100000), ("high", 100001), ("null", None)],
        )
        assert [row[0] for row in connection.execute(rendered)] == expected


def test_integer_literal_cast_keeps_source_filter_semantics():
    """Bug-13304: an integer CAST must execute via the preserved SQL predicate."""
    import sqlite3
    from src.parsing.sql_parser import parse_sql_to_ir

    source_sql = "SELECT x FROM t WHERE amount = CAST('123' AS INTEGER)"
    parsed = parse_sql_to_ir(source_sql, "model")
    bound = types.SimpleNamespace(
        logical_query=parsed, resolved_filters=parsed.filters, resolved_measures=[],
    )
    rendered = S._build_where_clause(
        "SELECT x FROM t", bound,
        dimensions_by_name={"amount": object()},
        _order_measures=[],
        field_expr_by_name={"amount": '"t"."amount"'},
        filter_col_type_by_name={"amount": "INTEGER"},
        _get_phys_expr=_phys_expr_factory({"amount": '"t"."amount"'}),
        _get_col_type=_col_type_factory({"amount": "INTEGER"}),
    )
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE t (x TEXT, amount INTEGER)")
        connection.executemany(
            "INSERT INTO t VALUES (?, ?)",
            [("match", 123), ("other", 124), ("null", None)],
        )
        expected = [row[0] for row in connection.execute(source_sql)]
        assert expected == ["match"]
        assert [row[0] for row in connection.execute(rendered)] == expected


def test_raw_where_numeric_literal_in_list_against_integer():
    out = _build(
        'SELECT x FROM t WHERE "d_year" IN (1999, 2000) OR "d_year" = 2001',
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "IN (1999, 2000)" in where and "= 2001" in where


# ---------------------------------------------------------------------------
# Bug-5539 (Codex round-3 findings 1 & 2): the strict numeric grammar must gate
# the BETWEEN-bound and unary-sign value shapes too, not only IN / binary
# comparison. A scientific / sign-wrapped form against a numeric column on the
# raw (unresolvable WHERE) path must fail loud; genuine integers/decimals still
# render bare on every shape.
# ---------------------------------------------------------------------------


def test_raw_where_between_scientific_bounds_against_integer_fails_loud():
    """`int_dim BETWEEN 1e9 AND 2e9` (under OR -> raw path) must fail loud — the
    BETWEEN low/high bounds previously skipped the strict validator (finding 1)."""
    with pytest.raises(SemanticBindingError):
        _build(
            'SELECT x FROM t WHERE "d_year" BETWEEN 1e9 AND 2e9 OR "d_year" = 5',
            dims=["d_year"],
            phys={"d_year": '"dt"."d_year"'},
            ctypes={"d_year": "INT64"},
        )


def test_raw_where_between_one_scientific_bound_against_integer_fails_loud():
    """Both bounds are validated independently — a single scientific bound is
    enough to fail loud."""
    with pytest.raises(SemanticBindingError):
        _build(
            'SELECT x FROM t WHERE "d_year" BETWEEN 1998 AND 2e9 OR "d_year" = 5',
            dims=["d_year"],
            phys={"d_year": '"dt"."d_year"'},
            ctypes={"d_year": "INT64"},
        )


def test_raw_where_between_genuine_integer_bounds_render_bare():
    """A genuine integer BETWEEN against INT64 renders bare bounds (no regress)."""
    out = _build(
        'SELECT x FROM t WHERE "d_year" BETWEEN 1998 AND 2000 OR "d_year" = 5',
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "BETWEEN 1998 AND 2000" in where


def test_raw_where_between_string_bounds_against_integer_retyped():
    """String BETWEEN bounds against a numeric column are re-typed to bare
    numerics (the BETWEEN shape now reaches the value-side re-typing)."""
    out = _build(
        "SELECT x FROM t WHERE \"d_year\" BETWEEN '1998' AND '2000' OR \"d_year\" = 5",
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "BETWEEN 1998 AND 2000" in where
    assert "'1998'" not in where and "'2000'" not in where


def test_raw_where_negative_scientific_against_integer_fails_loud():
    """`d_year = -1e9` parses as Neg(Literal('1e9')); the SIGNED spelling
    (``-1e9``) must be validated and fail loud (finding 2) — not leave the Neg
    to emit a bare ``-1e9`` token."""
    with pytest.raises(SemanticBindingError):
        _build(
            'SELECT x FROM t WHERE "d_year" = -1e9 OR "d_year" = 5',
            dims=["d_year"],
            phys={"d_year": '"dt"."d_year"'},
            ctypes={"d_year": "INT64"},
        )


def test_raw_where_negative_integer_against_integer_renders_bare():
    """A genuine negative integer (`d_year = -5`) renders bare with its sign."""
    out = _build(
        'SELECT x FROM t WHERE "d_year" = -5 OR "d_year" = 2000',
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "-5" in where and "= 2000" in where


def test_raw_where_negative_in_member_scientific_fails_loud():
    """A sign-wrapped scientific IN member (`IN (-1e9, 5)`) fails loud too —
    the Neg-step works inside an IN list, not only binary comparisons."""
    with pytest.raises(SemanticBindingError):
        _build(
            'SELECT x FROM t WHERE "d_year" IN (-1e9, 5) OR "d_year" = 2000',
            dims=["d_year"],
            phys={"d_year": '"dt"."d_year"'},
            ctypes={"d_year": "INT64"},
        )


# ---------------------------------------------------------------------------
# Bug-5538 (Codex round-2 finding 4): a semantic/physical bare-name collision
# must NOT mis-type the literal. The qualified (table_alias.column) resolver
# decides the rewritten physical column's type; an ambiguous bare name resolves
# to UNKNOWN (no wrong-type literal).
# ---------------------------------------------------------------------------


def _build_qualified(raw_query, *, dims, phys, qualified_ctypes, bare_ctypes=None):
    """Harness variant that supplies BOTH a qualified (table.column) type
    resolver and a bare-name resolver, exercising finding-4 precedence."""
    def _get_col_type(name: str):
        return (bare_ctypes or {}).get(name)

    def _get_col_type_for_field(field_node):
        tbl = getattr(field_node, "table", None)
        col = getattr(field_node, "name", None)
        if tbl and col:
            q = qualified_ctypes.get(f"{tbl.lower()}.{col.lower()}")
            if q is not None:
                return q
        if col:
            return _get_col_type(col)
        return None

    return S._build_where_clause(
        "SELECT x FROM t",
        _make_bound_query(raw_query),
        dimensions_by_name={d: object() for d in dims},
        _order_measures=[],
        field_expr_by_name={},
        filter_col_type_by_name={},
        _get_phys_expr=_phys_expr_factory(phys),
        _get_col_type=_get_col_type,
        _get_col_type_for_field=_get_col_type_for_field,
    )


# ---------------------------------------------------------------------------
# Bug-5546: a quoted fractional value is not an integer member. Genuine SQL
# numeric expressions retain their exact decimal type under Bug-10774.
# ---------------------------------------------------------------------------


def test_raw_where_fractional_literal_against_integer_fails_loud():
    """`d_year = '19.99'` against INT64 fails loud — a fractional literal is not
    a valid integer member, must not silently coerce to an empty result."""
    with pytest.raises(SemanticBindingError):
        _build(
            "SELECT x FROM t WHERE \"d_year\" = '19.99' OR \"d_year\" = '2000'",
            dims=["d_year"],
            phys={"d_year": '"dt"."d_year"'},
            ctypes={"d_year": "INT64"},
        )


def test_raw_where_sql_fraction_against_integer_retains_its_exact_type():
    """Bug-10774: SQL decimals are NUMERIC expressions under the PostgreSQL
    contract, distinct from the quoted/member rejection immediately above.
    """
    out = _build(
        'SELECT x FROM t WHERE "d_year" = 19.99 OR "d_year" = 2000',
        dims=["d_year"], phys={"d_year": '"dt"."d_year"'},
        ctypes={"d_year": "INT64"},
    )
    cast, = [node for node in sqlglot.parse_one(out, read="postgres").find_all(sqlglot.exp.Cast)
             if isinstance(node.this, sqlglot.exp.Literal)]
    assert cast.this.is_string and cast.this.this == "19.99"
    assert cast.to == sqlglot.exp.DataType.build("DECIMAL(4,2)")


@pytest.mark.parametrize("token,native", [
    ("9007199254740993.5", "DECIMAL"),
    ("0.0000000001", "BIGDECIMAL"),
    ("0.00000000000000000000000000000000000001", "BIGDECIMAL"),
])
def test_sql_fraction_translates_as_an_exact_decimal(token, native):
    from src.rewrite.conditions import sql_numeric_literal
    from src.rewrite.dialects import render_expression_for_dialect

    canonical = sql_numeric_literal(token).sql(dialect="postgres")
    # Reparse, as the actual final source boundary does: no in-memory marker.
    tree = sqlglot.parse_one(canonical, read="postgres")
    translated = render_expression_for_dialect(tree, "bigquery")
    cast = sqlglot.parse_one(translated, read="bigquery")
    assert cast.this.is_string and cast.this.this == token
    assert cast.to.this == sqlglot.exp.DataType.build(native).this


def test_unrepresentable_sql_fraction_refuses_instead_of_rounding():
    from src.rewrite.conditions import sql_numeric_literal
    from src.rewrite.dialects import render_expression_for_dialect

    with pytest.raises(SemanticBindingError, match="cannot exactly represent"):
        render_expression_for_dialect(sql_numeric_literal("0." + "0" * 38 + "1"), "bigquery")


@pytest.mark.parametrize("canonical", [
    "CAST('1.25' AS DECIMAL(3,1))",       # positive half rounding boundary
    "CAST('-1.25' AS DECIMAL(3,1))",      # negative half rounding boundary
    "CAST('99.95' AS DECIMAL(3,1))",      # positive precision overflow
    "CAST('-99.95' AS DECIMAL(3,1))",     # negative precision overflow
    "CAST(CAST('1.234' AS DECIMAL(5,2)) AS DECIMAL(4,1))",  # nested casts
    "CAST(NULL AS DECIMAL(3,1)) = CAST('1.25' AS DECIMAL(3,1))",  # NULL comparison
    "CAST(amount AS DECIMAL(18,2))",      # authored column cast
    "CAST(amount AS NUMERIC(18,2))",       # PostgreSQL synonym
])
def test_bigquery_parameterized_decimal_cast_refuses_semantic_loss(canonical):
    """Parameterized DECIMAL cannot silently lose PostgreSQL rounding/range semantics."""
    from src.rewrite.dialects import render_expression_for_dialect

    expression = sqlglot.parse_one(canonical, read="postgres")
    original = expression.copy()
    with pytest.raises(SemanticBindingError, match="precision/scale semantics"):
        render_expression_for_dialect(expression, "bigquery")
    assert expression == original


@pytest.mark.parametrize("path,shape", [
    ("raw", "gt"), ("raw", "reversed"), ("raw", "in"), ("raw", "between"),
    ("raw", "subquery"), ("raw", "aliased_subquery"),
    ("extracted", "gt"), ("extracted", "in"), ("extracted", "between"),
])
@pytest.mark.parametrize("coefficient,available", [
    (-(2**255), True), (2**255 - 1, True),
    (-(2**255) - 1, False), (2**255, False),
])
def test_exact_signed_decimal_native_boundaries_agree_across_filter_paths(
    path, shape, coefficient, available,
):
    """Bug-12110: both filter paths keep the signed coefficient through rendering."""
    from src.parsing.sql_parser import NumericLiteral
    from src.rewrite.conditions import _render_condition
    from src.rewrite.dialects import _transpile_to_dialect

    magnitude = abs(coefficient)
    token = ("-" if coefficient < 0 else "") + f"{magnitude // 10**38}.{magnitude % 10**38:038d}"
    if path == "raw":
        predicate = {
            "gt": '"i" > {literal}', "reversed": '{literal} < "i"',
            "in": '"i" IN ({literal}, 1)', "between": '"i" BETWEEN {literal} AND 1',
            "subquery": '"i" IN (SELECT {literal})',
            "aliased_subquery": '"i" IN (SELECT {literal} AS member)',
        }[shape].format(literal=token)
        canonical = _build(
            f'SELECT x FROM t WHERE {predicate} OR "i" IS NULL',
            dims=["i"], phys={"i": '"dt"."i"'}, ctypes={"i": "INT64"},
        )
    else:
        literal = NumericLiteral(float(token), token)
        operator = {"in": "in", "between": "between"}.get(shape, "gt")
        value = [literal, 1] if operator in {"in", "between"} else literal
        canonical = "SELECT i FROM t WHERE " + _render_condition('"i"', operator, value, col_type="INT64")
    if not available:
        with pytest.raises(SemanticBindingError, match="cannot exactly represent"):
            _transpile_to_dialect(canonical, "bigquery")
        return
    rendered = _transpile_to_dialect(canonical, "bigquery")
    tree = sqlglot.parse_one(rendered, read="bigquery")
    literals = [cast for cast in tree.find_all(sqlglot.exp.Cast)
                if isinstance(cast.this, sqlglot.exp.Literal) and cast.this.is_string]
    assert len(literals) == 1
    assert literals[0].this.this == token
    assert literals[0].to.this == sqlglot.exp.DType.BIGDECIMAL
    assert not isinstance(literals[0].parent, sqlglot.exp.Neg)


@pytest.mark.parametrize("predicate", [
    '"d_year" > {literal}',
    '"d_year" = {literal}',
    '"d_year" <> {literal}',
    '"d_year" IN ({literal}, 1, NULL)',
    '"d_year" NOT IN ({literal}, 1)',
    '"d_year" BETWEEN {literal} AND 2',
    '"d_year" > {literal} OR "d_year" = 0',
    '{literal} < "d_year"',
    '"d_year" IN (SELECT {literal})',
    '"d_year" IN (SELECT {literal} AS member)',
])
@pytest.mark.parametrize("token", ["0." + "0" * 37 + "1", "0." + "0" * 18 + "1"])
def test_spark_unsafe_sql_decimal_filters_refuse_before_execution(predicate, token):
    """Bug-11965: Spark cannot widen BIGINT and this scale without overflow."""
    from src.rewrite.dialects import _transpile_to_dialect

    canonical = _build(
        f'SELECT x FROM t WHERE {predicate.format(literal=token)}',
        dims=["d_year"], phys={"d_year": '"dt"."d_year"'}, ctypes={"d_year": "BIGINT"},
    )
    with pytest.raises(SemanticBindingError, match="Spark cannot.*exact"):
        _transpile_to_dialect(canonical, "spark")


@pytest.mark.parametrize("operator", ["gt", "eq", "neq", "in", "between"])
def test_spark_extracted_decimal_filters_use_the_same_exactness_boundary(operator):
    from src.parsing.sql_parser import NumericLiteral
    from src.rewrite.conditions import _render_condition
    from src.rewrite.dialects import _transpile_to_dialect

    token = "0." + "0" * 37 + "1"
    literal = NumericLiteral(float(token), token)
    value = [literal, 2] if operator in ("in", "between") else literal
    canonical = _render_condition('"i"', operator, value, col_type="BIGINT")
    with pytest.raises(SemanticBindingError, match="Spark cannot.*exact"):
        _transpile_to_dialect(f"SELECT i FROM t WHERE {canonical}", "spark")


@pytest.mark.parametrize("token", ["9007199254740993.5", "0.0000000001", "0." + "0" * 17 + "1"])
def test_spark_safe_intrinsic_decimals_retain_their_exact_text_and_scale(token):
    from src.rewrite.conditions import sql_numeric_literal
    from src.rewrite.dialects import render_expression_for_dialect

    original = sql_numeric_literal(token)
    reparsed = sqlglot.parse_one(original.sql(dialect="postgres"), read="postgres")
    rendered = render_expression_for_dialect(reparsed, "spark")
    cast = sqlglot.parse_one(rendered, read="spark")
    assert cast.this.is_string and cast.this.this == token
    assert cast.to == original.to
    assert reparsed == original


@pytest.mark.parametrize("path", ["raw", "extracted"])
@pytest.mark.parametrize("operator", ["in", "not_in"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("large", [
    "1000000000000000000000000000000000000.1",
    "-1000000000000000000000000000000000000.1",
    "1000000000000000000000000000000000000",
])
def test_spark_mixed_scale_members_refuse_the_unsafe_common_type(path, operator, reverse, large):
    """Bug-12084: individually safe operands can overflow as one IN list."""
    from src.parsing.sql_parser import NumericLiteral
    from src.rewrite.conditions import _render_condition
    from src.rewrite.dialects import _transpile_to_dialect

    tokens = [large, "0.000000000000000001"]
    if reverse:
        tokens.reverse()
    if path == "raw":
        keyword = "NOT IN" if operator == "not_in" else "IN"
        canonical = _build(
            f'SELECT x FROM t WHERE "d_year" {keyword} ({", ".join(tokens)})',
            dims=["d_year"], phys={"d_year": '"dt"."d_year"'}, ctypes={"d_year": "BIGINT"},
        )
    else:
        members = [NumericLiteral(float(token), token) if "." in token else int(token) for token in tokens]
        condition = _render_condition('"d_year"', operator, members, col_type="BIGINT")
        canonical = f"SELECT d_year FROM t WHERE {condition}"
    with pytest.raises(SemanticBindingError, match="Spark cannot.*exact"):
        _transpile_to_dialect(canonical, "spark")


@pytest.mark.parametrize("operator", ["in", "not_in"])
def test_spark_mixed_scale_members_keep_values_at_the_exact_common_width(operator):
    from src.parsing.sql_parser import NumericLiteral
    from src.rewrite.conditions import _render_condition
    from src.rewrite.dialects import _transpile_to_dialect

    tokens = ["10000000000000000000.1", "0.000000000000000001"]
    canonical = _render_condition('"i"', operator,
                                  [NumericLiteral(float(token), token) for token in tokens], col_type="BIGINT")
    rendered = _transpile_to_dialect(f"SELECT i FROM t WHERE {canonical}", "spark")
    assert rendered
    for token in tokens:
        assert token in rendered


@pytest.mark.parametrize("expression", [
    "CAST(1 AS TINYINT) IN ({tiny}, CAST(i AS BIGINT))",
    "{tiny} IN (CAST(i AS BIGINT), 1)",
    "(CAST(i AS BIGINT)) NOT IN ({large}, {small})",
])
def test_spark_integer_member_lists_check_the_left_and_every_member(expression):
    """Bug-12084: integer operands and exact decimals may appear on either side."""
    from shared.sqlglot_compat import exact_decimal_literal
    from src.rewrite.dialects import render_expression_for_dialect

    literals = {name: exact_decimal_literal(token).sql(dialect="postgres") for name, token in [
        ("tiny", "0." + "0" * 34 + "1"),
        ("large", "1000000000000000000000000000000000000.1"),
        ("small", "0.000000000000000001"),
    ]}
    tree = sqlglot.parse_one(expression.format(**literals), read="postgres")
    with pytest.raises(SemanticBindingError, match="Spark cannot.*exact"):
        render_expression_for_dialect(tree, "spark")


def test_spark_ordinary_requested_decimal_casts_are_unchanged():
    from src.rewrite.dialects import render_expression_for_dialect

    tree = sqlglot.parse_one("CAST('1.234' AS DECIMAL(38,38))", read="postgres")
    rendered = render_expression_for_dialect(tree, "spark")
    cast = sqlglot.parse_one(rendered, read="spark")
    assert cast.this == tree.this
    assert cast.to == tree.to


@pytest.mark.parametrize("expression", [
    "CAST('0.0000000000000000001' AS DECIMAL(19,19))",
    "CAST('0.00000000000000000000000000000000000001' AS DECIMAL(38,38))",
    "CAST('0.0000000000000000001' AS DECIMAL(19,19)) + CAST('0.0000000000000000001' AS DECIMAL(19,19))",
    "CAST('0.0000000000000000001' AS DECIMAL(19,19)) = CAST('0.0000000000000000001' AS DECIMAL(19,19))",
    "CAST('0.0000000000000000001' AS DECIMAL(19,19)) IN (CAST('0.0000000000000000001' AS DECIMAL(19,19)))",
    "CAST('0.0000000000000000001' AS DECIMAL(19,19)) BETWEEN CAST('0.0000000000000000001' AS DECIMAL(19,19)) AND CAST('0.0000000000000000001' AS DECIMAL(19,19))",
])
@pytest.mark.parametrize("consumer", ["expression", "projection", "uda"])
def test_spark_authored_decimal_expressions_keep_their_values(expression, consumer):
    """Bug-12063: the integer guard does not reject ordinary decimal casts."""
    from src.rewrite.dialects import _transpile_to_dialect, render_expression_for_dialect
    from src.rewrite.uda import _render_uda_expression

    tree = sqlglot.parse_one(expression, read="postgres")
    if consumer == "projection":
        rendered = _transpile_to_dialect(f"SELECT {expression} AS value", "spark")
        actual = sqlglot.parse_one(rendered, read="spark").expressions[0].this
    elif consumer == "uda":
        rendered = _render_uda_expression(expression=expression, table_alias="t", target_dialect="spark")
        actual = sqlglot.parse_one(rendered, read="spark")
    else:
        rendered = render_expression_for_dialect(tree, "spark")
        actual = sqlglot.parse_one(rendered, read="spark")
    expected_casts = [(cast.this, cast.to) for cast in tree.find_all(sqlglot.exp.Cast)]
    actual_casts = [(cast.this, cast.to) for cast in actual.find_all(sqlglot.exp.Cast)]
    assert actual_casts == expected_casts


@pytest.mark.parametrize("integer_type,scale,unsafe", [
    ("TINYINT", 35, False), ("TINYINT", 36, True),
    ("SMALLINT", 33, False), ("SMALLINT", 34, True),
    ("INT", 28, False), ("INT", 29, True),
    ("BIGINT", 18, False), ("BIGINT", 19, True),
])
def test_spark_decimal_comparison_uses_the_declared_integer_width(integer_type, scale, unsafe):
    """Bug-12063 / Bug-11965: authored integer casts retain exactness checks."""
    from src.rewrite.dialects import render_expression_for_dialect
    from shared.sqlglot_compat import exact_decimal_literal

    literal = exact_decimal_literal("0." + "0" * (scale - 1) + "1").sql(dialect="postgres")
    expression = sqlglot.parse_one(f"CAST(i AS {integer_type}) > {literal}", read="postgres")
    if unsafe:
        with pytest.raises(SemanticBindingError, match="Spark cannot.*exact"):
            render_expression_for_dialect(expression, "spark")
    else:
        assert render_expression_for_dialect(expression, "spark")


@pytest.mark.parametrize("canonical,native", [
    ("CAST(name AS VARCHAR(100))", sqlglot.exp.DType.TEXT),
])
def test_bigquery_ordinary_cast_targets_have_no_parameters(canonical, native):
    """Bug-11897: ordinary SQLGlot cast normalization remains in force."""
    from src.rewrite.dialects import render_expression_for_dialect

    tree = sqlglot.parse_one(canonical, read="postgres")
    original = tree.copy()
    translated = render_expression_for_dialect(tree, "bigquery")
    target = sqlglot.parse_one(translated, read="bigquery").to
    assert target.this == native
    assert not target.expressions
    assert tree == original


def test_bigquery_nested_parameterized_decimal_cast_refuses_semantic_loss():
    """A nested exact literal cannot justify dropping the outer scale constraint."""
    from src.rewrite.conditions import sql_numeric_literal
    from src.rewrite.dialects import render_expression_for_dialect

    token = "0.0000000001"
    tree = sqlglot.exp.Cast(
        this=sql_numeric_literal(token), to=sqlglot.exp.DataType.build("DECIMAL(18,2)"),
    )
    tree = sqlglot.parse_one(tree.sql(dialect="postgres"), read="postgres")
    original = tree.copy()
    with pytest.raises(SemanticBindingError, match="precision/scale semantics"):
        render_expression_for_dialect(tree, "bigquery")
    assert tree == original


def test_raw_where_fractional_literal_against_float_renders_bare():
    """A fractional literal against a FLOAT column stays a bare numeric literal
    — the integer-only guard must not over-reach to true numeric columns."""
    out = _build(
        "SELECT x FROM t WHERE \"unit_price\" = '19.99' OR \"unit_price\" = '5.00'",
        dims=["unit_price"],
        phys={"unit_price": '"f"."unit_price"'},
        ctypes={"unit_price": "FLOAT64"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "19.99" in where and "5.00" in where
    assert "'19.99'" not in where


def test_raw_where_qualified_resolver_types_by_table_column():
    """When the rewritten field carries its table alias, the qualified resolver
    picks the CORRECT (numeric) type even though a same-named semantic/physical
    twin of a different type exists — emit a bare numeric literal."""
    out = _build_qualified(
        'SELECT x FROM t WHERE "d_year" = \'1999\' OR "d_year" = \'2000\'',
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        # Qualified key resolves the physical INT column.
        qualified_ctypes={"dt.d_year": "INT64"},
        # Bare name (collision twin) declares STRING — must NOT win.
        bare_ctypes={"d_year": "STRING"},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "= 1999" in where and "= 2000" in where
    assert "'1999'" not in where


def test_raw_where_ambiguous_bare_name_resolves_to_unknown_keeps_string():
    """When the qualified resolver has no entry AND the bare name is ambiguous
    (resolver returns None), the value keeps the safe string-literal default —
    no wrong-typed (numeric) literal is guessed."""
    out = _build_qualified(
        'SELECT x FROM t WHERE "d_year" = \'1999\' OR "d_year" = \'2000\'',
        dims=["d_year"],
        phys={"d_year": '"dt"."d_year"'},
        # No qualified entry; bare resolver returns None (ambiguous → UNKNOWN).
        qualified_ctypes={},
        bare_ctypes={"d_year": None},
    )
    where = out.split(" WHERE ", 1)[1]
    assert "'1999'" in where and "'2000'" in where


@pytest.mark.parametrize("col_type,token", [
    ("NUMERIC", "9007199254740993.5"),
    ("DECIMAL(38,9)", "-9007199254740993.5"),
    ("BIGNUMERIC", "9007199254740993.5"),
    ("BIGDECIMAL(76,38)", "0.12345678901234567890123456789012345678"),
])
@pytest.mark.parametrize("shape", ["eq", "in", "between", "or", "subselect"])
@pytest.mark.parametrize("quoted", [False, True])
def test_f2_f4_decimal_members_retain_exact_type_across_predicate_paths(col_type, token, shape, quoted):
    """F2/F4: every member path preserves exact decimals at the source boundary."""
    from src.parsing.sql_parser import NumericLiteral
    from src.rewrite.conditions import _render_condition
    from src.rewrite.dialects import _transpile_to_dialect

    literal = f"'{token}'" if quoted else token
    predicate = {
        "eq": f'"n" = {literal}',
        "in": f'"n" IN ({literal}, NULL)',
        "between": f'"n" BETWEEN {literal} AND {literal}',
        "or": f'"n" = {literal} OR "n" IS NULL',
        "subselect": f'"n" IN (SELECT {literal})',
    }[shape]
    canonical = _build(
        f"SELECT x FROM t WHERE {predicate}", dims=["n"],
        phys={"n": '"dt"."n"'}, ctypes={"n": col_type},
    )
    candidates = [canonical]
    if shape in {"eq", "in", "between"}:
        value = token if quoted else NumericLiteral(float(token), token)
        members = [value, value] if shape == "between" else [value] if shape == "in" else value
        candidates.append("SELECT n FROM t WHERE " + _render_condition('"n"', shape, members, col_type=col_type))
    for candidate in candidates:
        tree = sqlglot.parse_one(_transpile_to_dialect(candidate, "bigquery"), read="bigquery")
        literals = list(tree.find_all(sqlglot.exp.Literal))
        assert all(node.is_string for node in literals)
        assert literals and all(node.this == token for node in literals)
        for node in literals:
            assert isinstance(node.parent, sqlglot.exp.Cast)
            assert node.parent.to.this in {sqlglot.exp.DType.DECIMAL, sqlglot.exp.DType.BIGDECIMAL}


@pytest.mark.parametrize("value", [1e-7, 1e20])
@pytest.mark.parametrize("col_type", ["NUMERIC", "BIGNUMERIC", "FLOAT64"])
def test_finite_json_numbers_keep_their_decimal_value(value, col_type):
    from decimal import Decimal
    from src.rewrite.conditions import _render_value

    node = sqlglot.parse_one(_render_value(value, col_type=col_type), read="postgres")
    literal = node.this if isinstance(node, sqlglot.exp.Cast) else node
    assert Decimal(literal.this) == Decimal(str(value))
