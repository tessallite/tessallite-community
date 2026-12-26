"""Known answers for the linked-fact source SQL construction."""
import re
import sqlite3

import pytest
import sqlglot
import sqlglot.expressions

from src.rewrite.fact_grain_sql import preserve_measure_row_grain

pytestmark = pytest.mark.unit


def _execute(sql, sales, budget, *, extra_sql="", columns=None, dimension_aliases=None):
    with sqlite3.connect(":memory:") as db:
        db.executescript("CREATE TABLE sales (region TEXT, value NUMERIC); CREATE TABLE budget (region TEXT, value NUMERIC);" + extra_sql)
        db.executemany("INSERT INTO sales VALUES (?, ?)", sales)
        db.executemany("INSERT INTO budget VALUES (?, ?)", budget)
        rendered = preserve_measure_row_grain(
            sql, columns_by_alias=columns or {"s": ["region", "value"], "b": ["region", "value"]},
            base_alias="s", dialect="sqlite", dimension_aliases=dimension_aliases,
        )
        return db.execute(rendered).fetchall()


def test_two_facts_preserve_each_physical_row_and_duplicate_values():
    sql = "SELECT SUM(s.value), SUM(b.value), COUNT(s.value), AVG(b.value) FROM sales s JOIN budget b ON s.region=b.region"
    assert _execute(sql, [("EMEA", 100)], [("EMEA", 60), ("EMEA", 40)]) == [(100, 100, 1, 50)]
    # Equal-valued physical rows must survive; DISTINCT(value) would return 100.
    assert _execute(sql, [("EMEA", 100), ("EMEA", 100)], [("EMEA", 60), ("EMEA", 40)]) == [(200, 100, 2, 50)]


def test_grain_filters_having_and_limit_apply_to_exact_measures():
    sql = """SELECT s.region, SUM(s.value) AS sales, SUM(b.value) AS budget
        FROM sales s JOIN budget b ON s.region=b.region WHERE s.region <> 'PRIVATE'
        GROUP BY s.region HAVING SUM(s.value)>50 ORDER BY SUM(b.value) DESC LIMIT 1"""
    assert _execute(sql, [("EMEA", 100), ("US", 20), ("PRIVATE", 999)],
                    [("EMEA", 60), ("EMEA", 40), ("US", 200), ("PRIVATE", 999)]) == [("EMEA", 100, 100)]


def test_outer_join_missing_row_is_not_an_actual_all_null_row():
    sql = "SELECT SUM(s.value), SUM(b.value), COUNT(b.region) FROM sales s LEFT JOIN budget b ON s.region=b.region"
    assert _execute(sql, [("EMEA", 100)], [(None, None)]) == [(100, None, 0)]


def test_nullable_real_rows_and_empty_scalar_population():
    sql = "SELECT SUM(s.value), COUNT(*), SUM(b.value) FROM sales s JOIN budget b ON s.region IS b.region"
    assert _execute(sql, [(None, 100)], [(None, 60), (None, 40)]) == [(100, 1, 100)]
    assert _execute(sql, [], [(None, 60)]) == [(None, 0, None)]


def test_three_fact_branch_does_not_multiply_any_measure():
    sql = """SELECT SUM(s.value), SUM(b.value), SUM(c.value)
        FROM sales s JOIN budget b ON s.region=b.region JOIN costs c ON s.region=c.region"""
    assert _execute(
        sql, [("EMEA", 100)], [("EMEA", 60), ("EMEA", 40)],
        extra_sql="CREATE TABLE costs (region TEXT, value NUMERIC); INSERT INTO costs VALUES ('EMEA', 7), ('EMEA', 8), ('EMEA', 9);",
        columns={"s": ["region", "value"], "b": ["region", "value"], "c": ["region", "value"]},
    ) == [(100, 100, 24)]


def test_member_query_over_one_dimension_runs_as_written():
    # Bug-13093: the shared-text collation check counts listed keys over a
    # dimension-only anchor; no fact is read, so no fact row can multiply.
    sql = """SELECT region, COUNT(*) AS n FROM (
        SELECT COALESCE(NULLIF(anchor.region, anchor.region), keys.value) AS region
        FROM (SELECT r.region AS region FROM regions r WHERE r.region = 'EMEA'
              GROUP BY r.region LIMIT 1) anchor
        CROSS JOIN (SELECT 'EMEA' AS value UNION ALL SELECT 'US') keys) member_keys
        GROUP BY region ORDER BY region"""
    rows = _execute(
        sql, [], [], dimension_aliases=frozenset({"r"}),
        extra_sql="CREATE TABLE regions (region TEXT); INSERT INTO regions VALUES ('EMEA'), ('US');",
    )
    assert rows == [("EMEA", 1), ("US", 1)]


@pytest.mark.parametrize("dialect, connector", [("postgres", "postgresql"), ("spark", "hadoop_spark")])
def test_lowered_member_query_passes_the_row_grain_rewrite_unchanged(dialect, connector):
    """A member request over a fact group with two facts: the comparison input
    is lowered by the first render, and the row-grain rewrite renders the
    statement and its subqueries again. Lowering applies once; a second render
    neither fails nor adds a second key proof."""
    from src.execution.member_comparison import MEMBER_ANCHOR, native_member_input
    from src.rewrite.dialects import render_tree_for_dialect

    sql = f"""SELECT region, COUNT(*) AS n, MIN(slot) AS slot FROM (
        SELECT COALESCE(NULLIF({MEMBER_ANCHOR}.region, {MEMBER_ANCHOR}.region), keys.value) AS region,
               keys.slot AS slot
        FROM (SELECT r.region AS region FROM regions AS r GROUP BY r.region LIMIT 1) AS {MEMBER_ANCHOR}
        CROSS JOIN (VALUES (CAST(NULL AS TEXT), 0)) AS keys(value, slot)) AS member_keys
        GROUP BY region ORDER BY region ASC NULLS LAST LIMIT 10"""
    with native_member_input("text", connector, keys=["EMEA", "US"]):
        lowered = render_tree_for_dialect(sqlglot.parse_one(sql, read="postgres"), dialect)
        assert lowered.count("_tessallite_key_verified") == 2  # the proof column and its MIN
        again = render_tree_for_dialect(sqlglot.parse_one(lowered, read=dialect), dialect, pg_canonical=False)
        assert again == lowered
        rendered = preserve_measure_row_grain(
            lowered, columns_by_alias={"r": ["region"]}, base_alias="r", dialect=dialect,
            dimension_aliases=frozenset({"r"}),
        )
    assert rendered == lowered


def test_two_facts_keep_exact_grain_when_dimensions_are_named():
    sql = """SELECT SUM(s.value), SUM(b.value) FROM sales s
        JOIN budget b ON s.region=b.region JOIN regions r ON r.region=s.region"""
    extra = "CREATE TABLE regions (region TEXT); INSERT INTO regions VALUES ('EMEA');"
    columns = {"s": ["region", "value"], "b": ["region", "value"], "r": ["region"]}
    assert _execute(sql, [("EMEA", 100)], [("EMEA", 60), ("EMEA", 40)], extra_sql=extra,
                    columns=columns, dimension_aliases=frozenset({"r"})) == [(100, 100)]
    # A table not known to be a dimension counts as a fact: no shortcut.
    assert _execute(sql, [("EMEA", 100)], [("EMEA", 60), ("EMEA", 40)], extra_sql=extra,
                    columns=columns, dimension_aliases=frozenset({"s"})) == [(100, 100)]


def test_group_on_many_side_preserves_each_group_without_allocating_sales():
    sql = """SELECT b.value, SUM(s.value), SUM(b.value)
        FROM sales s JOIN budget b ON s.region=b.region GROUP BY b.value ORDER BY b.value"""
    assert _execute(sql, [("EMEA", 100)], [("EMEA", 60), ("EMEA", 40)]) == [
        (40, 100, 40), (60, 100, 60),
    ]


def test_nonaggregated_source_population_is_not_collapsed():
    sql = "SELECT s.value, b.value FROM sales s JOIN budget b ON s.region=b.region ORDER BY b.value"
    assert _execute(sql, [("EMEA", 100)], [("EMEA", 60), ("EMEA", 40)]) == [(100, 40), (100, 60)]


def test_average_distinct_and_filtered_aggregate_keep_the_owners_rows():
    sql = """SELECT SUM(s.value), AVG(b.value),
        SUM(b.value) FILTER (WHERE b.value > 10), COUNT(DISTINCT b.value)
        FROM sales s JOIN budget b ON s.region=b.region"""
    assert _execute(sql, [("EMEA", 100), ("EMEA", 100), ("US", 200)],
                    [("EMEA", 10), ("US", 40)]) == [(400, 25, 40, 2)]


@pytest.mark.parametrize("join_type,expected", [
    ("INNER", (None, None)), ("LEFT", (107, None)),
    ("RIGHT", (None, 69)), ("FULL", (107, 69)),
])
def test_sparse_and_null_keys_follow_declared_join_preservation(join_type, expected):
    sql = f"SELECT SUM(s.value), SUM(b.value) FROM sales s {join_type} JOIN budget b ON s.region=b.region"
    assert _execute(sql, [("EMEA", 100), (None, 7)], [("US", 60), (None, 9)]) == [expected]


@pytest.mark.parametrize("join_type,expected", [
    ("INNER", (None, None)), ("LEFT", (None, None)),
    ("RIGHT", (None, 60)), ("FULL", (None, 60)),
])
def test_empty_fact_does_not_manufacture_values(join_type, expected):
    sql = f"SELECT SUM(s.value), SUM(b.value) FROM sales s {join_type} JOIN budget b ON s.region=b.region"
    assert _execute(sql, [], [("EMEA", 60)]) == [expected]


def test_cte_window_and_grouping_sets_refuse_clearly_before_execution():
    from src.ir.logical_query import SemanticBindingError

    with pytest.raises(SemanticBindingError, match="linked-fact CTE with aggregates"):
        preserve_measure_row_grain(
            "WITH base AS (SELECT s.value FROM sales s) "
            "SELECT SUM(s.value) FROM sales s JOIN budget b ON s.region = b.region",
            columns_by_alias={"s": ["region", "value"], "b": ["region", "value"]},
            base_alias="s",
            dialect="postgres",
        )
    with pytest.raises(SemanticBindingError, match="Nested/window"):
        preserve_measure_row_grain(
            "SELECT SUM(s.value) OVER () FROM sales s JOIN budget b ON s.region = b.region",
            columns_by_alias={"s": ["region", "value"], "b": ["region", "value"]},
            base_alias="s",
            dialect="postgres",
        )
    with pytest.raises(SemanticBindingError, match="Grouping sets"):
        preserve_measure_row_grain(
            "SELECT SUM(s.value) FROM sales s JOIN budget b ON s.region = b.region "
            "GROUP BY GROUPING SETS ((s.region))",
            columns_by_alias={"s": ["region", "value"], "b": ["region", "value"]},
            base_alias="s",
            dialect="postgres",
        )


def test_offset_skips_the_leading_grouped_row():
    sql = """SELECT s.region, SUM(s.value) AS sales, SUM(b.value) AS budget
        FROM sales s JOIN budget b ON s.region=b.region
        GROUP BY s.region HAVING SUM(s.value)>10 ORDER BY s.region LIMIT 1 OFFSET 1"""
    assert _execute(
        sql,
        [("EMEA", 100), ("US", 20)],
        [("EMEA", 60), ("EMEA", 40), ("US", 5)],
    ) == [("US", 20, 5)]


def test_refuse_unsupported_physical_column_types():
    """EXT-R1 §5.1 / S11: jsonb/array rows are not NullSafeEQ membership keys."""
    from src.ir.logical_query import SemanticBindingError

    sql = "SELECT SUM(s.value) FROM sales s JOIN budget b ON s.region = b.region"
    columns = {"s": ["region", "payload", "value"], "b": ["region", "value"]}
    with pytest.raises(SemanticBindingError, match=r"unsupported physical column type.*jsonb"):
        preserve_measure_row_grain(
            sql,
            columns_by_alias=columns,
            base_alias="s",
            dialect="postgres",
            column_types_by_alias={
                "s": ["text", "jsonb", "numeric"],
                "b": ["text", "numeric"],
            },
        )
    with pytest.raises(SemanticBindingError, match=r"unsupported physical column type.*integer\[\]"):
        preserve_measure_row_grain(
            sql,
            columns_by_alias={"s": ["region", "tags", "value"], "b": ["region", "value"]},
            base_alias="s",
            dialect="postgres",
            column_types_by_alias={
                "s": ["text", "integer[]", "numeric"],
                "b": ["text", "numeric"],
            },
        )


def test_scalar_column_types_still_preserve_exact_membership():
    sql = "SELECT SUM(s.value), SUM(b.value) FROM sales s JOIN budget b ON s.region=b.region"
    assert _execute(
        sql, [("EMEA", 100)], [("EMEA", 60), ("EMEA", 40)],
    ) == [(100, 100)]
    rendered = preserve_measure_row_grain(
        sql,
        columns_by_alias={"s": ["region", "value"], "b": ["region", "value"]},
        base_alias="s",
        dialect="sqlite",
        column_types_by_alias={
            "s": ["text", "numeric"],
            "b": ["text", "numeric"],
        },
    )
    with sqlite3.connect(":memory:") as db:
        db.executescript(
            "CREATE TABLE sales (region TEXT, value NUMERIC);"
            "CREATE TABLE budget (region TEXT, value NUMERIC);"
        )
        db.executemany("INSERT INTO sales VALUES (?, ?)", [("EMEA", 100)])
        db.executemany("INSERT INTO budget VALUES (?, ?)", [("EMEA", 60), ("EMEA", 40)])
        assert db.execute(rendered).fetchall() == [(100, 100)]


def test_column_types_length_mismatch_refuses():
    from src.ir.logical_query import SemanticBindingError

    with pytest.raises(SemanticBindingError, match="column types must match"):
        preserve_measure_row_grain(
            "SELECT SUM(s.value) FROM sales s JOIN budget b ON s.region = b.region",
            columns_by_alias={"s": ["region", "value"], "b": ["region", "value"]},
            base_alias="s",
            dialect="postgres",
            column_types_by_alias={
                "s": ["text"],  # malformed vs two columns
                "b": ["text", "numeric"],
            },
        )


# Bug-10319: a declared primary key identifies a physical row on its own.
_KEYED = """CREATE TABLE payments (payment_id INTEGER PRIMARY KEY, region TEXT, amount NUMERIC, payload TEXT);
CREATE TABLE settlements (settlement_id INTEGER PRIMARY KEY, payment_id INTEGER, amount NUMERIC, payload TEXT);
INSERT INTO payments VALUES (1, 'EMEA', 100, '{}'), (2, 'EMEA', 100, '{}'), (3, 'US', 50, '[1]');
INSERT INTO settlements VALUES (10, 1, 60, NULL), (11, 1, 40, NULL), (12, 2, 100, NULL), (13, 2, 100, NULL);"""
_KEYED_COLUMNS = {
    "p": ["payment_id", "region", "amount", "payload"],
    "s": ["settlement_id", "payment_id", "amount", "payload"],
}
_KEYED_TYPES = {"p": ["integer", "text", "numeric", "jsonb"], "s": ["integer", "integer", "numeric", "jsonb"]}


def _keyed(sql, *, keys):
    rendered = preserve_measure_row_grain(
        sql, columns_by_alias=_KEYED_COLUMNS, base_alias="p", dialect="sqlite",
        key_columns_by_alias=keys,
    )
    with sqlite3.connect(":memory:") as db:
        db.executescript(_KEYED)
        return rendered, db.execute(rendered).fetchall()


def test_declared_key_identifies_rows_without_the_rest_of_the_row():
    sql = """SELECT p.region, SUM(p.amount), SUM(s.amount), COUNT(s.amount)
        FROM payments p LEFT JOIN settlements s ON s.payment_id = p.payment_id
        GROUP BY p.region ORDER BY p.region"""
    keyed, rows = _keyed(sql, keys={"p": ["payment_id"], "s": ["settlement_id"]})
    # Two equal EMEA payments stay two rows; four settlements are not multiplied.
    assert rows == [("EMEA", 200, 300, 4), ("US", 50, None, 0)]
    whole, whole_rows = _keyed(sql, keys={})
    assert whole_rows == rows
    # Only each table's key is carried into the population (2 identity columns
    # instead of all 8), compared with plain equality rather than NULL-safe.
    assert len(set(re.findall(r'"_row_\d+_\d+"', keyed))) == 2
    assert len(set(re.findall(r'"_row_\d+_\d+"', whole))) == 8
    assert '"p"."payment_id" = "_fact_population"."_row_0_0"' in keyed
    assert '"s"."settlement_id" = "_fact_population"."_row_1_0"' in keyed


def test_unrelated_complex_column_no_longer_refuses_a_keyed_table():
    from src.ir.logical_query import SemanticBindingError

    sql = "SELECT SUM(p.amount), SUM(s.amount) FROM payments p JOIN settlements s ON s.payment_id = p.payment_id"
    preserve_measure_row_grain(
        sql, columns_by_alias=_KEYED_COLUMNS, base_alias="p", dialect="postgres",
        column_types_by_alias=_KEYED_TYPES,
        key_columns_by_alias={"p": ["payment_id"], "s": ["settlement_id"]},
    )
    # A table without a declared key still compares the whole row, so the
    # complex column still refuses.
    with pytest.raises(SemanticBindingError, match="unsupported physical column type"):
        preserve_measure_row_grain(
            sql, columns_by_alias=_KEYED_COLUMNS, base_alias="p", dialect="postgres",
            column_types_by_alias=_KEYED_TYPES,
            key_columns_by_alias={"p": ["payment_id"]},
        )


# Bug-10316: the row-security compiler's user-mapping semijoin is admitted.
_MAPPING = "(SELECT region_code FROM user_region_map WHERE user_id = 'ana')"


def test_user_mapping_semijoin_filters_linked_fact_rows_without_multiplying():
    sql = f"""SELECT p.region, SUM(p.amount), SUM(s.amount)
        FROM payments p LEFT JOIN settlements s ON s.payment_id = p.payment_id
        WHERE p.region IN {_MAPPING}
        GROUP BY p.region ORDER BY p.region"""
    admitted = frozenset({sqlglot.parse_one(sql, read="sqlite").find(sqlglot.exp.Subquery).sql(dialect="sqlite")})
    rendered = preserve_measure_row_grain(
        sql, columns_by_alias=_KEYED_COLUMNS, base_alias="p", dialect="sqlite",
        key_columns_by_alias={"p": ["payment_id"], "s": ["settlement_id"]},
        security_subqueries=admitted,
    )
    with sqlite3.connect(":memory:") as db:
        db.executescript(_KEYED + """
            CREATE TABLE user_region_map (user_id TEXT, region_code TEXT);
            INSERT INTO user_region_map VALUES ('ana', 'EMEA'), ('bob', 'US');""")
        # Ana sees EMEA only: 2 payments of 100, 4 settlements totalling 300.
        assert db.execute(rendered).fetchall() == [("EMEA", 200, 300)]


def test_a_subquery_the_security_compiler_did_not_produce_still_refuses():
    from src.ir.logical_query import SemanticBindingError

    sql = f"""SELECT SUM(p.amount) FROM payments p JOIN settlements s ON s.payment_id = p.payment_id
        WHERE p.region IN {_MAPPING}"""
    with pytest.raises(SemanticBindingError, match="Nested/window"):
        preserve_measure_row_grain(
            sql, columns_by_alias=_KEYED_COLUMNS, base_alias="p", dialect="sqlite",
            security_subqueries=frozenset({"(SELECT 1)"}),
        )


@pytest.mark.parametrize("group_by", [
    "GROUPING SETS ((s.region), ())",
    "ROLLUP (s.region)",
    "CUBE (s.region)",
])
def test_grouping_constructs_refuse_when_parsed_into_group_expressions(monkeypatch, group_by):
    """Bug-10466: newer sqlglot (>=30.19) places GROUPING SETS/CUBE/ROLLUP in
    ``Group.expressions`` instead of their own arg slots. The refusal must not
    depend on which slot the parser used."""
    from src.ir.logical_query import SemanticBindingError
    from src.rewrite import fact_grain_sql

    real_parse_one = sqlglot.parse_one

    def parse_like_newer_sqlglot(sql, **kwargs):
        tree = real_parse_one(sql, **kwargs)
        group = tree.args.get("group")
        if group is not None:
            moved = []
            for key in ("grouping_sets", "cube", "rollup"):
                moved.extend(group.args.get(key) or [])
                group.set(key, None)
            group.set("expressions", list(group.expressions) + moved)
        return tree

    monkeypatch.setattr(fact_grain_sql.sqlglot, "parse_one", parse_like_newer_sqlglot)
    with pytest.raises(SemanticBindingError, match="Grouping sets"):
        preserve_measure_row_grain(
            "SELECT SUM(s.value) FROM sales s JOIN budget b ON s.region = b.region "
            f"GROUP BY {group_by}",
            columns_by_alias={"s": ["region", "value"], "b": ["region", "value"]},
            base_alias="s",
            dialect="postgres",
        )


# Bug-10467: Redshift has no IS NOT DISTINCT FROM, and sqlglot still renders
# NullSafeEQ that way for it. Dialects with the operator keep it; Redshift gets
# the spelled-out form with the same NULL-matches-NULL membership.
_NULL_GRAIN_SQL = (
    "SELECT s.region, SUM(s.value), SUM(b.value) "
    "FROM sales s LEFT JOIN budget b ON s.region = b.region GROUP BY s.region"
)
_NULL_GRAIN_COLUMNS = {"s": ["region", "value"], "b": ["region", "value"]}


@pytest.mark.parametrize("dialect", ["postgres", "bigquery", "snowflake", "spark", "tsql"])
def test_null_safe_membership_keeps_the_native_operator(dialect):
    rendered = preserve_measure_row_grain(
        _NULL_GRAIN_SQL, columns_by_alias=_NULL_GRAIN_COLUMNS, base_alias="s", dialect=dialect,
    )
    assert "IS NOT DISTINCT FROM" in rendered
    sqlglot.parse_one(rendered, read=dialect)


def test_redshift_null_safe_membership_avoids_is_not_distinct_from():
    rendered = preserve_measure_row_grain(
        _NULL_GRAIN_SQL, columns_by_alias=_NULL_GRAIN_COLUMNS, base_alias="s", dialect="redshift",
    )
    assert "DISTINCT FROM" not in rendered.upper()
    assert (
        '("_fact_grain"."_grain_0" = "_fact_population"."_grain_0" OR '
        '("_fact_grain"."_grain_0" IS NULL AND "_fact_population"."_grain_0" IS NULL))'
    ) in rendered
    sqlglot.parse_one(rendered, read="redshift")
    # Same known answer as the native operator, including a NULL grain group and
    # NULL-valued physical rows (executed on SQLite, which accepts both forms).
    sales = [(None, 100), (None, 5), ("EMEA", 7), ("EMEA", None)]
    budget = [("EMEA", 60), ("EMEA", 40), (None, 999)]
    answers = {}
    for dialect, text in (("redshift", rendered), ("sqlite", None)):
        with sqlite3.connect(":memory:") as db:
            db.executescript("CREATE TABLE sales (region TEXT, value NUMERIC); CREATE TABLE budget (region TEXT, value NUMERIC);")
            db.executemany("INSERT INTO sales VALUES (?, ?)", sales)
            db.executemany("INSERT INTO budget VALUES (?, ?)", budget)
            text = text or preserve_measure_row_grain(
                _NULL_GRAIN_SQL, columns_by_alias=_NULL_GRAIN_COLUMNS, base_alias="s", dialect="sqlite",
            )
            answers[dialect] = sorted(db.execute(text).fetchall(), key=str)
    assert answers["redshift"] == answers["sqlite"] == [("EMEA", 7, 100), (None, 105, None)]
