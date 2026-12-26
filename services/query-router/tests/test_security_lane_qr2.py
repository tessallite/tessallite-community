"""Query-router security lane (QR-2) regression guards.

Covers the pure/unit-testable fixes in the CLS/RLS + rewrite + drill batch:

  * Bug-6133 — RLS role-predicate values escape per TARGET dialect (sqlglot),
    not ANSI-only, so ``O'Brien`` is not corrupted on BigQuery/Spark.
  * Bug-6383 — contains/notContains preserve literal wildcard matches through
    SQLGlot translation.
  * Bug-6123 — the WHERE renderer types numeric literals when a column type
    is supplied (bare token vs quoted string).
  * Bug-6382 — project-id match is UUID/case-insensitive (no false 403).
  * Bug-6273 — drill override_agg is validated against a supported allow-list.
  * Bug-6229 — count_distinct + cumulation family is caught as ineligible.
"""
import pytest
import sqlglot

from shared.security.predicate_compiler import CompiledPredicate, _compile_dsl_expression
from shared.schemas.measure_formats import (
    SEMI_ADDITIVE_INELIGIBLE_FAMILIES,
    TIME_VARIANT_FAMILY,
)

from src.api.filter_contract import (
    SemanticFilter,
    build_logical_filters,
    project_ids_match,
)
from src.rewrite.conditions import _render_condition
from src.rewrite.dialects import render_predicate_for_dialect
from src.drill.semantic_builder import DrillSemanticError, _resolve_drill_agg
from test_postgres_function_semantics import _matches_tsql_like


@pytest.mark.parametrize(
    ("connector", "dialect", "expression", "expected"),
    [
        ("sqlserver", "tsql", "dimension_equals('region.code', 'O''Brien')", ["O'Brien"]),
        ("hadoop_spark", "spark", "in('region.code', 'a''b', 'c')", ["a'b", "c"]),
    ],
)
def test_row_security_literals_survive_target_rendering(connector, dialect, expression, expected):
    compiled = CompiledPredicate(
        sql_expression=_compile_dsl_expression(expression, connector),
        active_rule_ids=("rule",),
        security_dimension_columns=("code",),
    )
    rendered = render_predicate_for_dialect(compiled, dialect)
    predicate = sqlglot.parse_one(f"SELECT 1 WHERE {rendered}", read=dialect).args["where"].this
    assert [literal.this for literal in predicate.find_all(sqlglot.exp.Literal) if literal.is_string] == expected


# ---------------------------------------------------------------------------
# Bug-6383 — contains/notContains emit a portable ESCAPE clause
# ---------------------------------------------------------------------------

class TestLikeEscapeClause:
    def _one(self, raw_op: str) -> object:
        [lf] = build_logical_filters(
            [SemanticFilter(dimension="name", operator=raw_op, value="10%_x")]
        )
        return lf

    def test_contains_sets_like_escape_and_escapes_wildcards(self):
        lf = self._one("contains")
        assert lf.operator == "like"
        assert lf.like_escape == "\\"
        assert lf.value == "%10\\%\\_x%"

    def test_not_contains_sets_like_escape(self):
        lf = self._one("notContains")
        assert lf.operator == "not_like"
        assert lf.like_escape == "\\"

    def test_render_contains_emits_escape_clause(self):
        lf = self._one("contains")
        sql = _render_condition('"name"', lf.operator, lf.value, like_escape=lf.like_escape)
        assert sql == "\"name\" LIKE '%10\\%\\_x%' ESCAPE '\\'"

    def test_raw_like_has_no_escape_clause(self):
        [lf] = build_logical_filters(
            [SemanticFilter(dimension="name", operator="like", value="E%")]
        )
        assert lf.like_escape is None
        sql = _render_condition('"name"', lf.operator, lf.value, like_escape=lf.like_escape)
        assert sql == "\"name\" LIKE 'E%'"
        assert "ESCAPE" not in sql

    @pytest.mark.parametrize("dialect", ["postgres", "spark", "tsql", "snowflake"])
    def test_contains_preserves_literal_wildcards_after_translation(self, dialect):
        from src.rewrite.dialects import _transpile_to_dialect
        lf = self._one("contains")
        sql = _render_condition('"name"', lf.operator, lf.value, like_escape=lf.like_escape)
        out = _transpile_to_dialect(f"SELECT 1 WHERE {sql}", dialect)
        node = sqlglot.parse_one(out, read=dialect)
        esc = node.find(sqlglot.exp.Escape)
        if dialect == "tsql":
            assert esc is None
            pattern = node.find(sqlglot.exp.Like).expression.this
            assert _matches_tsql_like("prefix 10%_x suffix", pattern)
            assert not _matches_tsql_like("prefix 10abx suffix", pattern)
            return
        assert esc is not None
        assert esc.expression.this  # non-empty escape character

    def test_bigquery_omits_escape_clause(self):
        from src.rewrite.dialects import _transpile_to_dialect
        lf = self._one("contains")
        sql = _render_condition('"name"', lf.operator, lf.value, like_escape=lf.like_escape)
        out = _transpile_to_dialect(f"SELECT 1 WHERE {sql}", "bigquery")
        assert "ESCAPE" not in out.upper(), f"BigQuery must not emit ESCAPE: {out}"
        node = sqlglot.parse_one(out, read="bigquery")
        assert node.find(sqlglot.exp.Like) is not None
        assert node.find(sqlglot.exp.Escape) is None


# ---------------------------------------------------------------------------
# Bug-6123 — numeric-literal typing when a column type is supplied
# ---------------------------------------------------------------------------

class TestNumericLiteralTyping:
    def test_numeric_column_renders_bare_token(self):
        assert _render_condition('"qty"', "eq", "100", "INTEGER") == '"qty" = 100'

    def test_text_column_quotes_value(self):
        assert _render_condition('"region"', "eq", "US", "TEXT") == "\"region\" = 'US'"

    def test_untyped_still_quotes_a_string_value(self):
        # Without a column type the renderer cannot know it is numeric — this is
        # exactly the bypass the wiring fix closes upstream by SUPPLYING the type.
        assert _render_condition('"qty"', "eq", "100", None) == "\"qty\" = '100'"


# ---------------------------------------------------------------------------
# Bug-6382 — project-id match is UUID/case-insensitive
# ---------------------------------------------------------------------------

class TestProjectIdsMatch:
    def test_case_variant_uuid_matches(self):
        u = "3F2504E0-4F89-41D3-9A0C-0305E82C3301"
        assert project_ids_match(u.lower(), u.upper()) is True

    def test_braced_uuid_matches(self):
        u = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
        assert project_ids_match(u, "{" + u + "}") is True

    def test_different_uuids_do_not_match(self):
        assert project_ids_match(
            "3f2504e0-4f89-41d3-9a0c-0305e82c3301",
            "00000000-0000-0000-0000-000000000000",
        ) is False

    def test_none_or_empty_never_matches(self):
        assert project_ids_match(None, "x") is False
        assert project_ids_match("", "") is False
        assert project_ids_match("abc", "  ") is False

    def test_non_uuid_falls_back_to_casefold(self):
        assert project_ids_match("Proj-A", "proj-a") is True


# ---------------------------------------------------------------------------
# Bug-6273 — drill override_agg allow-list
# ---------------------------------------------------------------------------

class TestDrillOverrideAgg:
    def test_missing_override_leaves_calculation_to_model(self):
        assert _resolve_drill_agg(None) is None
        assert _resolve_drill_agg("  ") is None

    def test_supported_override_is_normalized(self):
        assert _resolve_drill_agg("avg") == "AVG"
        assert _resolve_drill_agg("count_distinct") == "COUNT_DISTINCT"

    def test_unsupported_override_rejected(self):
        with pytest.raises(DrillSemanticError):
            _resolve_drill_agg("sum(x); drop table")
        with pytest.raises(DrillSemanticError):
            _resolve_drill_agg("median")


# ---------------------------------------------------------------------------
# Bug-6229 — count_distinct + cumulation family is ineligible
# ---------------------------------------------------------------------------

class TestCountDistinctCumulationFamilies:
    def test_period_to_date_and_moving_window_are_ineligible(self):
        # These are exactly the families whose window rendering SUMs per-period
        # base values — non-additive for count_distinct.
        assert "period_to_date" in SEMI_ADDITIVE_INELIGIBLE_FAMILIES
        assert "moving_window" in SEMI_ADDITIVE_INELIGIBLE_FAMILIES

    def test_ytd_maps_to_ineligible_family(self):
        assert TIME_VARIANT_FAMILY["ytd"] in SEMI_ADDITIVE_INELIGIBLE_FAMILIES
        assert TIME_VARIANT_FAMILY["trailing_n"] in SEMI_ADDITIVE_INELIGIBLE_FAMILIES

    def test_lag_and_prior_period_stay_eligible(self):
        # Parallel-period / lag reference ONE prior period's distinct count,
        # which is correct — they must NOT be blocked.
        assert TIME_VARIANT_FAMILY["lag"] not in SEMI_ADDITIVE_INELIGIBLE_FAMILIES
        assert TIME_VARIANT_FAMILY["prior_year"] not in SEMI_ADDITIVE_INELIGIBLE_FAMILIES
