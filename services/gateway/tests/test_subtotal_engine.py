"""Tests for the subtotal engine — detection, query generation, and result merging."""

from decimal import Decimal

import pytest
from src.dax.subtotal_engine import (
    SubtotalHierarchy,
    SubtotalLevel,
    GrainQuery,
    GrainResult,
    SUBTOTAL_LEVEL_KEY,
    SUBTOTAL_GRAIN_KEY,
    SUBTOTAL_GRAIN_PREFIX,
    detect_subtotal_hierarchies,
    detect_flat_attribute_rollups,
    build_subtotal_queries,
    build_multi_subtotal_queries,
    merge_grain_results,
    merge_multi_hierarchy_results,
    normalize_grain_caption_columns,
)


@pytest.mark.parametrize("subtotal_alias", ["country__caption", "lattice_country_label"])
def test_grain_caption_bindings_share_one_schema_without_overwriting_real_keys(subtotal_alias):
    """Bug-12036: maps describe their own grain, even with arbitrary aliases."""
    hierarchy = SubtotalHierarchy(
        hierarchy_name="Geo", mdx_dim_name="Geo", mdx_hier_name="Geo",
        levels=[SubtotalLevel(name="Country", dim_name="country", ordinal=0),
                SubtotalLevel(name="City", dim_name="country__caption", ordinal=1)],
    )
    detail = GrainResult(
        GrainQuery("", "jdbc", 1, "detail", ["country", "country__caption"]),
        ["country", "country__caption", "country__caption_2", "Amount"],
        [{"country": "GB", "country__caption": "London", "country__caption_2": "United Kingdom", "Amount": 10}],
        caption_columns={"country": "country__caption_2"},
    )
    parent = GrainResult(
        GrainQuery("", "jdbc", 0, "Country", ["country"]),
        ["country", subtotal_alias, "Amount"],
        [{"country": "GB", subtotal_alias: "United Kingdom", "Amount": 30}],
        caption_columns={"country": subtotal_alias},
    )
    captions = normalize_grain_caption_columns(detail, [parent])
    columns, rows = merge_grain_results(detail, [parent], hierarchy)
    assert captions == {"country": "country__caption_2"}
    assert len(columns) == len(set(columns))
    assert parent.rows[0][captions["country"]] == "United Kingdom"
    assert subtotal_alias not in parent.rows[0]
    detail_row = next(row for row in rows if row[SUBTOTAL_LEVEL_KEY] == "detail")
    assert detail_row["country__caption"] == "London"
    assert detail_row[captions["country"]] == "United Kingdom"
    assert [row["Amount"] for row in rows] == [30, 10]


# ---- Fixtures ----

def _make_hierarchy_meta():
    return [
        {
            "name": "Calendar",
            "levels": [
                {"name": "Year", "ordinal": 0, "time_unit": "year",
                 "key_attribute_id": "y-attr", "key_attribute_source": "user_defined_attribute"},
                {"name": "Month", "ordinal": 1, "time_unit": "month",
                 "key_attribute_id": "m-attr", "key_attribute_source": "user_defined_attribute"},
                {"name": "Day", "ordinal": 2, "time_unit": "day",
                 "key_attribute_id": "d-attr", "key_attribute_source": "physical_column"},
            ],
        }
    ]


def _make_level_dim_map():
    return {
        "calendar": {
            "year": "business_date_year",
            "month": "business_date_month",
            "day": "business_date",
        }
    }


def _make_hierarchy():
    return SubtotalHierarchy(
        hierarchy_name="Calendar",
        mdx_dim_name="Business Date",
        mdx_hier_name="Calendar",
        levels=[
            SubtotalLevel(name="Year", ordinal=0, dim_name="business_date_year", time_unit="year"),
            SubtotalLevel(name="Month", ordinal=1, dim_name="business_date_month", time_unit="month"),
            SubtotalLevel(name="Day", ordinal=2, dim_name="business_date", time_unit="day"),
        ],
    )


def _make_measures_meta():
    return [
        {"name": "transaction_amount", "default_agg": "sum", "semi_additive_behavior": None},
        {"name": "account_balance", "default_agg": "last_non_empty", "semi_additive_behavior": "last_non_empty",
         "semi_additive_account_column_id": "cust-col", "date_dimension_column_id": "date-col"},
        {"name": "unique_customers", "default_agg": "count_distinct", "semi_additive_behavior": None},
        {"name": "max_transaction", "default_agg": "max", "semi_additive_behavior": None},
    ]


# ---- Detection tests ----

class TestDetectSubtotalHierarchies:

    def test_detects_members_on_hierarchy(self):
        col_expr = "{[Measures].[transaction_amount]}"
        row_expr = "NON EMPTY [Business Date].[Calendar].MEMBERS"
        result = detect_subtotal_hierarchies(
            col_expr, row_expr,
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        assert len(result) == 1
        assert result[0].hierarchy_name == "Calendar"
        assert len(result[0].levels) == 3
        assert result[0].levels[0].name == "Year"

    def test_detects_allMembers_variant(self):
        col_expr = "{[Measures].[amount]}"
        row_expr = "[Business Date].[Calendar].AllMembers"
        result = detect_subtotal_hierarchies(
            col_expr, row_expr,
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        assert len(result) == 1

    def test_ignores_level_specific_members(self):
        col_expr = "{[Measures].[amount]}"
        row_expr = "[Business Date].[Calendar].[Month].MEMBERS"
        result = detect_subtotal_hierarchies(
            col_expr, row_expr,
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        assert len(result) == 0

    def test_two_part_level_scoped_members_not_subtotal(self):
        """Bug-6892: Excel emits a level-scoped request as
        [Hierarchy].[Level].Members — the same two-part shape as
        [Dim].[Hier].Members. When the first part is the hierarchy and the
        second names one of its LEVELS, no subtotal expansion may trigger
        (it grouped the SQL by every grain and a Year pivot returned
        day-level rows)."""
        col_expr = "{[Measures].[amount]}"
        row_expr = "{[Calendar].[Year].Members}"
        result = detect_subtotal_hierarchies(
            col_expr, row_expr,
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        assert result == []

    def test_two_part_hier_repeated_still_subtotal(self):
        """[Hier].[Hier].Members (SSAS self-qualified form) is still a full
        hierarchy expansion."""
        col_expr = "{[Measures].[amount]}"
        row_expr = "{[Calendar].[Calendar].Members}"
        result = detect_subtotal_hierarchies(
            col_expr, row_expr,
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        assert len(result) == 1
        assert result[0].hierarchy_name == "Calendar"

    def test_explicit_all_qualifier_still_subtotal(self):
        """Bug-9766: real Excel PivotTable subtotal requests use the
        EXPLICIT form [Dim].[Hier].[(All)].Members, not the bare two-part
        [Dim].[Hier].Members form the earlier tests use. Before the fix,
        the level-scoped exclusion (Bug-6892, see
        test_two_part_level_scoped_members_not_subtotal below) treated the
        literal `(All)` bracket exactly like a real level name (e.g.
        [Year]) and excluded it too — so no real Excel subtotal request
        ever triggered detection, subtotal_hierarchies came back empty,
        and every subtotal/grand-total row rendered with a blank value."""
        col_expr = "{[Measures].[amount]}"
        row_expr = "{[Business Date].[Calendar].[(All)].Members}"
        result = detect_subtotal_hierarchies(
            col_expr, row_expr,
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        assert len(result) == 1
        assert result[0].hierarchy_name == "Calendar"

    def test_explicit_all_qualifier_crossjoin_multi_hierarchy(self):
        """The real failing shape: multiple hierarchies CrossJoin'd, each
        with its own explicit [(All)].Members qualifier — the exact MDX
        Excel sends for a multi-dimension PivotTable with subtotals on."""
        col_expr = "{[Measures].[amount]}"
        row_expr = (
            "CrossJoin("
            "Hierarchize(AddCalculatedMembers({[Business Date].[Calendar].[(All)].Members})), "
            "Hierarchize(AddCalculatedMembers({[Business Date].[Calendar].[(All)].Members}))"
            ")"
        )
        result = detect_subtotal_hierarchies(
            col_expr, row_expr,
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        # Same hierarchy referenced twice in one axis still dedupes to one entry.
        assert len(result) == 1

    def test_explicit_all_qualifier_children_not_members_ignored(self):
        """[(All)].Children is a real level-population query (the top data
        level's members only), not a subtotal request — must not trigger."""
        col_expr = "{[Measures].[amount]}"
        row_expr = "{[Business Date].[Calendar].[(All)].Children}"
        result = detect_subtotal_hierarchies(
            col_expr, row_expr,
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        assert result == []

    def test_explicit_real_level_qualifier_still_excluded(self):
        """Bug-6892 regression: a genuine level name in the qualifier
        position ([Month], not [(All)]) must still be excluded — the fix
        must not widen the exclusion's carve-out beyond the literal
        `(All)` bracket."""
        col_expr = "{[Measures].[amount]}"
        row_expr = "{[Business Date].[Calendar].[Month].Members}"
        result = detect_subtotal_hierarchies(
            col_expr, row_expr,
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        assert result == []

    def test_malformed_all_captions_do_not_trigger_subtotals(self):
        for token in ("((All))", "(All", "All)", "( A l l )"):
            result = detect_subtotal_hierarchies(
                "", f"[Business Date].[Calendar].[{token}].Members",
                _make_hierarchy_meta(), _make_level_dim_map(),
            )
            assert result == [], token

    def test_ignores_when_no_members(self):
        col_expr = "{[Measures].[amount]}"
        row_expr = "[Business Date].[Calendar].[2024]"
        result = detect_subtotal_hierarchies(
            col_expr, row_expr,
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        assert len(result) == 0

    def test_no_duplicate_detection(self):
        col_expr = ""
        row_expr = "[Business Date].[Calendar].MEMBERS, [Business Date].[Calendar].MEMBERS"
        result = detect_subtotal_hierarchies(
            col_expr, row_expr,
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        assert len(result) == 1

    def test_ignores_expansion_text_inside_string_data(self):
        assert detect_subtotal_hierarchies(
            "", '"[Business Date].[Calendar].Members"',
            _make_hierarchy_meta(), _make_level_dim_map(),
        ) == []
        owned = detect_subtotal_hierarchies(
            "", 'StrToSet("{[Business Date].[Calendar].Members}")',
            _make_hierarchy_meta(), _make_level_dim_map(),
        )
        assert len(owned) == 1

    def test_preserves_escaped_hierarchy_name_for_response(self):
        hierarchy_meta = [{
            "name": "Calendar]Fiscal",
            "levels": [{"name": "Year", "ordinal": 0}],
        }]
        level_dim_map = {"calendar]fiscal": {"year": "calendar_year"}}
        result = detect_subtotal_hierarchies(
            "", "{[Business Date].[Calendar]]Fiscal].[(All)].Members}",
            hierarchy_meta, level_dim_map,
        )
        assert len(result) == 1
        assert result[0].hierarchy_name == "Calendar]Fiscal"
        assert result[0].mdx_hier_name == "Calendar]Fiscal"


# ---- Flat-attribute rollup detection tests (Bug-9766 remaining scope) ----

class TestDetectFlatAttributeRollups:
    """detect_flat_attribute_rollups is deliberately SEPARATE from
    detect_subtotal_hierarchies -- see both functions' docstrings for why
    (folding flat attributes into subtotal_hierarchies silently disabled
    LAST_NON_EMPTY safety guards in xmla_server.py that have nothing to do
    with a flat, non-time attribute).

    A LONE flat attribute on an axis never triggers detection here -- see
    test_lone_flat_attribute_never_detected below and the function's own
    docstring for why: Excel sends the identical MDX shape for "just show
    this field" and "show this field with a rollup", and the existing
    flat-pivot LAST_NON_EMPTY path already handles the lone-dimension case
    correctly on its own. Every positive-detection test below therefore
    uses a CrossJoin of at least two dimensions on the same axis, matching
    the real, DEBUG-log-captured Excel MDX for the reported bug.
    """

    def test_explicit_all_qualifier_detects_flat_attribute(self):
        col_expr = "{[Measures].[base_amount]}"
        row_expr = (
            "CrossJoin("
            "Hierarchize(AddCalculatedMembers({[account_type].[account_type].[(All)].Members})), "
            "Hierarchize(AddCalculatedMembers({[aml_flag].[aml_flag].[(All)].Members}))"
            ")"
        )
        result = detect_flat_attribute_rollups(
            col_expr, row_expr, {"account_type", "aml_flag", "active_flag"},
        )
        assert {h.mdx_dim_name for h in result} == {"account_type", "aml_flag"}
        account_type_result = next(h for h in result if h.mdx_dim_name == "account_type")
        assert len(account_type_result.levels) == 1
        assert account_type_result.levels[0].dim_name == "account_type"
        assert account_type_result.levels[0].ordinal == 0

    def test_plain_members_form_also_detects(self):
        col_expr = "{[Measures].[base_amount]}"
        row_expr = "CrossJoin({[account_type].[account_type].Members}, {[aml_flag].[aml_flag].Members})"
        result = detect_flat_attribute_rollups(
            col_expr, row_expr, {"account_type", "aml_flag"},
        )
        assert {h.mdx_dim_name for h in result} == {"account_type", "aml_flag"}

    def test_lone_flat_attribute_never_detected(self):
        """The far more common shape than a multi-dimension rollup: a
        SINGLE flat attribute alone on its axis, no CrossJoin. Excel sends
        this exact MDX shape for an ordinary single-field PivotTable with
        no subtotal desired -- it must NOT be treated as a rollup request,
        or a plain flat-pivot LAST_NON_EMPTY query (already correctly
        handled by _flat_lne_hidden_time_dim) would be wrongly refused as
        a fabricated subtotal-plus-LNE conflict. This is not hypothetical:
        it broke test_lne_control_base_measure_on_the_axis_is_already_
        correct and three siblings during development of this fix."""
        col_expr = "{[Measures].[base_amount]}"
        row_expr = "{[account_type].[account_type].[(All)].Members}"
        result = detect_flat_attribute_rollups(
            col_expr, row_expr, {"account_type"},
        )
        assert result == []

    def test_drilldown_all_with_empty_options_detects_flat_attribute(self):
        row_expr = (
            "DrilldownLevel({{[account_type].[account_type].[All]}},,,"
            "INCLUDE_CALC_MEMBERS)"
        )

        result = detect_flat_attribute_rollups("", row_expr, {"account_type"})

        assert [rollup.mdx_dim_name for rollup in result] == ["account_type"]

    def test_quoted_drilldown_text_does_not_detect_flat_attribute(self):
        row_expr = (
            'MetadataCall("DrilldownLevel('
            '{[account_type].[account_type].[All]})")'
        )

        assert detect_flat_attribute_rollups(
            "", row_expr, {"account_type"},
        ) == []

    def test_crossjoin_of_multiple_flat_attributes_all_detected(self):
        """The exact real Excel shape reproduced live on the investor demo:
        three flat attribute dimensions CrossJoin'd on Rows, each with its
        own explicit [(All)].Members qualifier."""
        col_expr = "{[Measures].[base_amount]}"
        row_expr = (
            "CrossJoin(CrossJoin("
            "Hierarchize(AddCalculatedMembers({[account_type].[account_type].[(All)].Members})), "
            "Hierarchize(AddCalculatedMembers({[aml_flag].[aml_flag].[(All)].Members}))"
            "), "
            "Hierarchize(AddCalculatedMembers({[active_flag].[active_flag].[(All)].Members}))"
            ")"
        )
        result = detect_flat_attribute_rollups(
            col_expr, row_expr, {"account_type", "aml_flag", "active_flag"},
        )
        assert {h.mdx_dim_name for h in result} == {"account_type", "aml_flag", "active_flag"}
        assert all(len(h.levels) == 1 for h in result)

    def test_name_not_in_standalone_attribute_set_not_detected(self):
        """A dimension not present in standalone_attribute_names (e.g. a
        hierarchy-level backing column already excluded from the catalogue
        by Bug-6890's dedup, or simply an unknown name) must not be
        misdetected as an independently rollup-able attribute, even when
        CrossJoin'd with a genuinely detectable one."""
        col_expr = "{[Measures].[base_amount]}"
        row_expr = (
            "CrossJoin("
            "{[business_date_calendar_year].[business_date_calendar_year].[(All)].Members}, "
            "{[account_type].[account_type].[(All)].Members}"
            ")"
        )
        result = detect_flat_attribute_rollups(
            col_expr, row_expr, {"account_type"},
        )
        assert [h.mdx_dim_name for h in result] == ["account_type"]

    def test_mismatched_dim_and_hier_parts_not_detected(self):
        """A standalone attribute's canonical unique name is always
        [name].[name] -- a mismatched pair cannot be this dimension in its
        self-qualified form, even if both names happen to be known."""
        col_expr = "{[Measures].[base_amount]}"
        row_expr = (
            "CrossJoin("
            "{[account_type].[something_else].Members}, "
            "{[aml_flag].[aml_flag].Members}"
            ")"
        )
        result = detect_flat_attribute_rollups(
            col_expr, row_expr, {"account_type", "something_else", "aml_flag"},
        )
        assert [h.mdx_dim_name for h in result] == ["aml_flag"]

    def test_level_scoped_form_not_detected(self):
        """The parser excludes this level-scoped form because its middle
        segment isn't the special-cased (All) qualifier, so it
        contributes no match at all to this axis -- covered here alongside
        two OTHER genuinely CrossJoin'd attributes so the axis still meets
        the 2+-distinct-dimensions threshold and the exclusion is isolated
        to the level-scoped form specifically, not just "too few matches"."""
        col_expr = "{[Measures].[base_amount]}"
        row_expr = (
            "CrossJoin(CrossJoin("
            "{[account_type].[account_type].[SomeLevel].Members}, "
            "{[aml_flag].[aml_flag].Members}"
            "), "
            "{[active_flag].[active_flag].Members}"
            ")"
        )
        result = detect_flat_attribute_rollups(
            col_expr, row_expr, {"account_type", "aml_flag", "active_flag"},
        )
        assert sorted(h.mdx_dim_name for h in result) == ["active_flag", "aml_flag"]

    def test_empty_standalone_attribute_set_detects_nothing(self):
        col_expr = "{[Measures].[base_amount]}"
        row_expr = (
            "CrossJoin("
            "{[account_type].[account_type].[(All)].Members}, "
            "{[aml_flag].[aml_flag].Members}"
            ")"
        )
        result = detect_flat_attribute_rollups(col_expr, row_expr, set())
        assert result == []

    def test_no_duplicate_detection(self):
        col_expr = ""
        row_expr = (
            "[account_type].[account_type].MEMBERS, "
            "[account_type].[account_type].MEMBERS, "
            "[aml_flag].[aml_flag].MEMBERS"
        )
        result = detect_flat_attribute_rollups(
            col_expr, row_expr, {"account_type", "aml_flag"},
        )
        assert sorted(h.mdx_dim_name for h in result) == ["account_type", "aml_flag"]

    def test_hierarchy_and_attribute_detectors_are_independent(self):
        """Real hierarchies never appear in detect_flat_attribute_rollups's
        results, and a flat attribute never appears in
        detect_subtotal_hierarchies's -- confirming the two functions stay
        cleanly partitioned on the same MDX."""
        col_expr = "{[Measures].[amount]}"
        row_expr = (
            "CrossJoin("
            "Hierarchize(AddCalculatedMembers({[Business Date].[Calendar].[(All)].Members})), "
            "Hierarchize(AddCalculatedMembers({[account_type].[account_type].[(All)].Members}))"
            ")"
        )
        hierarchy_result = detect_subtotal_hierarchies(
            col_expr, row_expr, _make_hierarchy_meta(), _make_level_dim_map(),
        )
        attribute_result = detect_flat_attribute_rollups(
            col_expr, row_expr, {"account_type"},
        )
        assert [h.hierarchy_name for h in hierarchy_result] == ["Calendar"]
        assert [h.mdx_dim_name for h in attribute_result] == ["account_type"]


# ---- Query generation tests ----

class TestBuildSubtotalQueries:

    def test_generates_queries_for_each_grain(self):
        hierarchy = _make_hierarchy()
        canonical = {
            "transaction_amount": "transaction_amount",
            "unique_customers": "unique_customers",
        }
        queries = build_subtotal_queries(
            mdx_dims=["business_date_year", "business_date_month", "business_date"],
            mdx_measures=["transaction_amount", "unique_customers"],
            where_sql_clauses=[],
            model_slug="modely",
            measures_meta=_make_measures_meta(),
            hierarchy=hierarchy,
            measure_canonical=canonical,
        )
        assert len(queries) == 3
        ordinals = sorted(q.grain_ordinal for q in queries)
        assert ordinals == [-1, 0, 1]

    def test_month_subtotal_has_year_and_month(self):
        hierarchy = _make_hierarchy()
        canonical = {"transaction_amount": "transaction_amount"}
        queries = build_subtotal_queries(
            mdx_dims=["business_date_year", "business_date_month", "business_date"],
            mdx_measures=["transaction_amount"],
            where_sql_clauses=[],
            model_slug="modely",
            measures_meta=[{"name": "transaction_amount", "default_agg": "sum"}],
            hierarchy=hierarchy,
            measure_canonical=canonical,
        )
        month_q = next(q for q in queries if q.grain_ordinal == 1)
        assert '"business_date_year"' in month_q.sql
        assert '"business_date_month"' in month_q.sql
        assert '"business_date"' not in month_q.sql

    def test_grand_total_has_no_hierarchy_dims(self):
        hierarchy = _make_hierarchy()
        canonical = {"transaction_amount": "transaction_amount"}
        queries = build_subtotal_queries(
            mdx_dims=["region_code", "business_date_year", "business_date_month", "business_date"],
            mdx_measures=["transaction_amount"],
            where_sql_clauses=[],
            model_slug="modely",
            measures_meta=[{"name": "transaction_amount", "default_agg": "sum"}],
            hierarchy=hierarchy,
            measure_canonical=canonical,
        )
        gt_q = next(q for q in queries if q.grain_ordinal == -1)
        assert '"region_code"' in gt_q.sql
        assert '"business_date_year"' not in gt_q.sql

    def test_semi_additive_measure_is_sent_bare_at_every_grain(self):
        """Bug-10617 (intentional change from the SUM proxy): the router
        applies the closing-balance rule at each grain; an explicit SUM would
        add balances across dates."""
        hierarchy = _make_hierarchy()
        canonical = {"account_balance": "account_balance"}
        queries = build_subtotal_queries(
            mdx_dims=["business_date_year", "business_date_month", "business_date"],
            mdx_measures=["account_balance"],
            where_sql_clauses=[],
            model_slug="modely",
            measures_meta=_make_measures_meta(),
            hierarchy=hierarchy,
            measure_canonical=canonical,
        )
        year_q = next(q for q in queries if q.grain_ordinal == 0)
        assert year_q.sql == (
            'SELECT "business_date_year", "account_balance" FROM "modely" '
            'GROUP BY "business_date_year" ORDER BY "business_date_year"'
        )
        for q in queries:
            assert 'SUM("account_balance")' not in q.sql
        grand = next(q for q in queries if q.grain_ordinal == -1)
        assert grand.sql == 'SELECT "account_balance" FROM "modely" GROUP BY ()'

    def test_count_distinct_preserved(self):
        hierarchy = _make_hierarchy()
        canonical = {"unique_customers": "unique_customers"}
        queries = build_subtotal_queries(
            mdx_dims=["business_date_year", "business_date_month", "business_date"],
            mdx_measures=["unique_customers"],
            where_sql_clauses=[],
            model_slug="modely",
            measures_meta=_make_measures_meta(),
            hierarchy=hierarchy,
            measure_canonical=canonical,
        )
        year_q = next(q for q in queries if q.grain_ordinal == 0)
        assert 'COUNT(DISTINCT "unique_customers")' in year_q.sql

    def test_where_clauses_propagated(self):
        hierarchy = _make_hierarchy()
        canonical = {"transaction_amount": "transaction_amount"}
        queries = build_subtotal_queries(
            mdx_dims=["business_date_year", "business_date_month", "business_date"],
            mdx_measures=["transaction_amount"],
            where_sql_clauses=['"region_code" = \'US\''],
            model_slug="modely",
            measures_meta=[{"name": "transaction_amount", "default_agg": "sum"}],
            hierarchy=hierarchy,
            measure_canonical=canonical,
        )
        for q in queries:
            assert "region_code" in q.sql

    def test_max_aggregation_preserved(self):
        hierarchy = _make_hierarchy()
        canonical = {"max_transaction": "max_transaction"}
        queries = build_subtotal_queries(
            mdx_dims=["business_date_year", "business_date_month", "business_date"],
            mdx_measures=["max_transaction"],
            where_sql_clauses=[],
            model_slug="modely",
            measures_meta=_make_measures_meta(),
            hierarchy=hierarchy,
            measure_canonical=canonical,
        )
        year_q = next(q for q in queries if q.grain_ordinal == 0)
        assert 'MAX("max_transaction")' in year_q.sql

    def test_avg_aggregation_preserved(self):
        hierarchy = _make_hierarchy()
        meta = _make_measures_meta() + [
            {"name": "avg_amount", "default_agg": "avg", "semi_additive_behavior": None},
        ]
        canonical = {"avg_amount": "avg_amount"}
        queries = build_subtotal_queries(
            mdx_dims=["business_date_year", "business_date_month", "business_date"],
            mdx_measures=["avg_amount"],
            where_sql_clauses=[],
            model_slug="modely",
            measures_meta=meta,
            hierarchy=hierarchy,
            measure_canonical=canonical,
        )
        year_q = next(q for q in queries if q.grain_ordinal == 0)
        assert 'AVG("avg_amount")' in year_q.sql

    @pytest.mark.parametrize(
        "token,expected",
        [
            ("p50", 'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "latency")'),
            ("p25", 'PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY "latency")'),
            ("median", 'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "latency")'),
            ("average", 'AVG("latency")'),
        ],
    )
    def test_subtotals_and_all_member_use_shared_exact_aggregate_renderer(self, token, expected):
        hierarchy = _make_hierarchy()
        queries = build_subtotal_queries(
            mdx_dims=["business_date_year", "business_date_month", "business_date"],
            mdx_measures=["latency"],
            where_sql_clauses=[],
            model_slug="modely",
            measures_meta=[{"name": "latency", "default_agg": token, "semi_additive_behavior": None}],
            hierarchy=hierarchy,
            measure_canonical={"latency": "latency"},
        )
        subtotal = next(q for q in queries if q.grain_ordinal == 0)
        grand_total = next(q for q in queries if q.grain_ordinal == -1)
        for query in (subtotal, grand_total):
            assert expected in query.sql
            assert "P50(" not in query.sql and "P25(" not in query.sql

    def test_mixed_measures_each_uses_own_agg(self):
        hierarchy = _make_hierarchy()
        canonical = {
            "transaction_amount": "transaction_amount",
            "account_balance": "account_balance",
            "unique_customers": "unique_customers",
            "max_transaction": "max_transaction",
        }
        queries = build_subtotal_queries(
            mdx_dims=["business_date_year", "business_date_month", "business_date"],
            mdx_measures=["transaction_amount", "account_balance", "unique_customers", "max_transaction"],
            where_sql_clauses=[],
            model_slug="modely",
            measures_meta=_make_measures_meta(),
            hierarchy=hierarchy,
            measure_canonical=canonical,
        )
        year_q = next(q for q in queries if q.grain_ordinal == 0)
        assert 'SUM("transaction_amount")' in year_q.sql
        # Bug-10617: semi-additive is sent bare (was the SUM proxy).
        assert '"account_balance"' in year_q.sql
        assert 'SUM("account_balance")' not in year_q.sql
        assert 'COUNT(DISTINCT "unique_customers")' in year_q.sql
        assert 'MAX("max_transaction")' in year_q.sql

    def test_single_level_hierarchy_produces_grand_total_only(self):
        single_level = SubtotalHierarchy(
            hierarchy_name="Region",
            mdx_dim_name="Region",
            mdx_hier_name="Region",
            levels=[
                SubtotalLevel(name="Country", ordinal=0, dim_name="country_code"),
            ],
        )
        canonical = {"transaction_amount": "transaction_amount"}
        queries = build_subtotal_queries(
            mdx_dims=["country_code"],
            mdx_measures=["transaction_amount"],
            where_sql_clauses=[],
            model_slug="modely",
            measures_meta=[{"name": "transaction_amount", "default_agg": "sum"}],
            hierarchy=single_level,
            measure_canonical=canonical,
        )
        assert len(queries) == 1
        assert queries[0].grain_ordinal == -1
        assert queries[0].level_name == "Grand Total"


# ---- LAST_NON_EMPTY computation tests ----


# ---- Merge tests ----

class TestMergeGrainResults:

    def _make_detail_result(self, hierarchy):
        rows = [
            {"business_date_year": "2024", "business_date_month": "2024-01",
             "business_date": "2024-01-15", "amount": 100},
            {"business_date_year": "2024", "business_date_month": "2024-01",
             "business_date": "2024-01-20", "amount": 200},
            {"business_date_year": "2024", "business_date_month": "2024-02",
             "business_date": "2024-02-10", "amount": 300},
        ]
        return GrainResult(
            query=GrainQuery(
                sql="", protocol="jdbc", grain_ordinal=2,
                level_name="Day",
                dim_cols=["business_date_year", "business_date_month", "business_date"],
            ),
            columns=["business_date_year", "business_date_month", "business_date", "amount"],
            rows=rows,
        )

    def _make_subtotal_results(self):
        month_rows = [
            {"business_date_year": "2024", "business_date_month": "2024-01", "amount": 300},
            {"business_date_year": "2024", "business_date_month": "2024-02", "amount": 300},
        ]
        year_rows = [
            {"business_date_year": "2024", "amount": 600},
        ]
        grand_rows = [
            {"amount": 600},
        ]
        return [
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=1,
                                 level_name="Month", dim_cols=["business_date_year", "business_date_month"]),
                columns=["business_date_year", "business_date_month", "amount"],
                rows=month_rows,
            ),
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=0,
                                 level_name="Year", dim_cols=["business_date_year"]),
                columns=["business_date_year", "amount"],
                rows=year_rows,
            ),
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=-1,
                                 level_name="Grand Total", dim_cols=[]),
                columns=["amount"],
                rows=grand_rows,
            ),
        ]

    def test_merge_produces_hierarchical_order(self):
        hierarchy = _make_hierarchy()
        detail = self._make_detail_result(hierarchy)
        subtotals = self._make_subtotal_results()

        columns, rows = merge_grain_results(detail, subtotals, hierarchy)

        levels = [r[SUBTOTAL_LEVEL_KEY] for r in rows]
        assert levels[0] == "Grand Total"
        assert levels[1] == "Year"
        assert levels[2] == "Month"
        assert levels[3] == "detail"
        assert levels[4] == "detail"
        assert levels[5] == "Month"
        assert levels[6] == "detail"

    def test_merge_preserves_all_rows(self):
        hierarchy = _make_hierarchy()
        detail = self._make_detail_result(hierarchy)
        subtotals = self._make_subtotal_results()

        columns, rows = merge_grain_results(detail, subtotals, hierarchy)
        assert len(rows) == 7  # 3 detail + 2 month + 1 year + 1 grand

    def test_sum_subtotal_values_correct(self):
        """SUM subtotal at month grain = sum of detail rows in that month."""
        hierarchy = _make_hierarchy()
        detail = self._make_detail_result(hierarchy)
        subtotals = self._make_subtotal_results()
        columns, rows = merge_grain_results(detail, subtotals, hierarchy)
        jan_sub = next(
            r for r in rows
            if r[SUBTOTAL_LEVEL_KEY] == "Month" and r.get("business_date_month") == "2024-01"
        )
        assert jan_sub["amount"] == 300  # 100 + 200
        gt = next(r for r in rows if r[SUBTOTAL_LEVEL_KEY] == "Grand Total")
        assert gt["amount"] == 600

    def test_max_subtotal_values_correct(self):
        """MAX subtotal at month grain = max of detail rows in that month."""
        hierarchy = _make_hierarchy()
        detail_rows = [
            {"business_date_year": "2024", "business_date_month": "2024-01",
             "business_date": "2024-01-15", "max_val": 50},
            {"business_date_year": "2024", "business_date_month": "2024-01",
             "business_date": "2024-01-20", "max_val": 80},
            {"business_date_year": "2024", "business_date_month": "2024-02",
             "business_date": "2024-02-10", "max_val": 60},
        ]
        detail = GrainResult(
            query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=2,
                             level_name="Day",
                             dim_cols=["business_date_year", "business_date_month", "business_date"]),
            columns=["business_date_year", "business_date_month", "business_date", "max_val"],
            rows=detail_rows,
        )
        subtotals = [
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=1,
                                 level_name="Month",
                                 dim_cols=["business_date_year", "business_date_month"]),
                columns=["business_date_year", "business_date_month", "max_val"],
                rows=[
                    {"business_date_year": "2024", "business_date_month": "2024-01", "max_val": 80},
                    {"business_date_year": "2024", "business_date_month": "2024-02", "max_val": 60},
                ],
            ),
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=0,
                                 level_name="Year", dim_cols=["business_date_year"]),
                columns=["business_date_year", "max_val"],
                rows=[{"business_date_year": "2024", "max_val": 80}],
            ),
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=-1,
                                 level_name="Grand Total", dim_cols=[]),
                columns=["max_val"],
                rows=[{"max_val": 80}],
            ),
        ]
        columns, rows = merge_grain_results(detail, subtotals, hierarchy)
        year_row = next(r for r in rows if r[SUBTOTAL_LEVEL_KEY] == "Year")
        assert year_row["max_val"] == 80
        gt_row = next(r for r in rows if r[SUBTOTAL_LEVEL_KEY] == "Grand Total")
        assert gt_row["max_val"] == 80

    def test_single_level_merge_grand_total_only(self):
        """Single-level hierarchy produces only detail + grand total rows."""
        single = SubtotalHierarchy(
            hierarchy_name="Region",
            mdx_dim_name="Region",
            mdx_hier_name="Region",
            levels=[
                SubtotalLevel(name="Country", ordinal=0, dim_name="country_code"),
            ],
        )
        detail = GrainResult(
            query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=0,
                             level_name="detail", dim_cols=["country_code"]),
            columns=["country_code", "amount"],
            rows=[
                {"country_code": "US", "amount": 100},
                {"country_code": "UK", "amount": 200},
            ],
        )
        subtotals = [
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=-1,
                                 level_name="Grand Total", dim_cols=[]),
                columns=["amount"],
                rows=[{"amount": 300}],
            ),
        ]
        columns, rows = merge_grain_results(detail, subtotals, single)
        levels = [r[SUBTOTAL_LEVEL_KEY] for r in rows]
        assert "Grand Total" in levels
        assert levels.count("detail") == 2
        assert len(rows) == 3


# ---- Multi-hierarchy fixtures ----

def _make_calendar_hierarchy():
    return SubtotalHierarchy(
        hierarchy_name="Calendar",
        mdx_dim_name="Business Date",
        mdx_hier_name="Calendar",
        levels=[
            SubtotalLevel(name="Year", ordinal=0, dim_name="cal_year", time_unit="year"),
            SubtotalLevel(name="Month", ordinal=1, dim_name="cal_month", time_unit="month"),
            SubtotalLevel(name="Day", ordinal=2, dim_name="cal_day", time_unit="day"),
        ],
    )


def _make_region_hierarchy():
    return SubtotalHierarchy(
        hierarchy_name="Region",
        mdx_dim_name="Region",
        mdx_hier_name="Region",
        levels=[
            SubtotalLevel(name="Country", ordinal=0, dim_name="country"),
            SubtotalLevel(name="City", ordinal=1, dim_name="city"),
        ],
    )


def _two_hierarchies():
    return [_make_calendar_hierarchy(), _make_region_hierarchy()]


def _multi_measures_meta():
    return [
        {"name": "revenue", "default_agg": "sum"},
        {"name": "balance", "default_agg": "last_non_empty"},
    ]


def _multi_canonical():
    return {"revenue": "revenue", "balance": "balance"}


def _multi_detail_rows():
    """6 detail rows: 2 countries × 3 dates."""
    return [
        {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-15",
         "country": "US", "city": "NYC", "revenue": 100, "balance": 1000},
        {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-31",
         "country": "US", "city": "NYC", "revenue": 200, "balance": 1100},
        {"cal_year": "2024", "cal_month": "2024-02", "cal_day": "2024-02-15",
         "country": "US", "city": "NYC", "revenue": 150, "balance": 1200},
        {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-15",
         "country": "DE", "city": "Berlin", "revenue": 50, "balance": 500},
        {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-31",
         "country": "DE", "city": "Berlin", "revenue": 80, "balance": 550},
        {"cal_year": "2024", "cal_month": "2024-02", "cal_day": "2024-02-15",
         "country": "DE", "city": "Berlin", "revenue": 70, "balance": 600},
    ]


# ---- Multi-hierarchy query generation tests ----

class TestBuildMultiSubtotalQueries:

    def test_bug_9244_three_flat_row_fields_generate_the_full_lattice(self):
        """Three flat row fields plan the full 2^3 - 1 lattice (Bug-9845); the
        nested-prefix subset the retired calculated-total profile needed
        (Bug-9244) is gone with it (Bug-9874). The nested-prefix grains are
        still present, in the engine's canonical order."""
        names = ["account_type", "refund_flag", "source_system"]
        hierarchies = [
            SubtotalHierarchy(
                hierarchy_name=name,
                mdx_dim_name=name,
                mdx_hier_name=name,
                levels=[SubtotalLevel(name=name, ordinal=0, dim_name=name)],
                axis=1,
                is_flat_attribute_rollup=True,
            )
            for name in names
        ]

        queries = build_multi_subtotal_queries(
            mdx_dims=names,
            mdx_measures=["average_base_amount"],
            where_sql_clauses=[],
            model_slug="modely",
            measures_meta=[{
                "name": "average_base_amount",
                "default_agg": "avg",
            }],
            hierarchies=hierarchies,
            measure_canonical={"average_base_amount": "average_base_amount"},
        )

        grains = [query.grain_per_hierarchy for query in queries]
        assert len(grains) == 7
        assert len({tuple(sorted(g.items())) for g in grains}) == 7
        for nested in (
            {"account_type": 0, "refund_flag": 0, "source_system": -1},
            {"account_type": 0, "refund_flag": -1, "source_system": -1},
            {"account_type": -1, "refund_flag": -1, "source_system": -1},
        ):
            assert nested in grains
        assert {"account_type": 0, "refund_flag": 0, "source_system": 0} not in grains
        by_grain = {tuple(sorted(q.grain_per_hierarchy.items())): q for q in queries}
        assert by_grain[tuple(sorted(
            {"account_type": -1, "refund_flag": -1, "source_system": -1}.items()
        ))].dim_cols == []
        assert all("AVG(" in query.sql for query in queries)

    def test_two_hierarchies_produce_correct_query_count(self):
        """Calendar 4 options (detail,Month,Year,All) × Region 3 (detail,Country,All) = 12 - 1 = 11."""
        queries = build_multi_subtotal_queries(
            mdx_dims=["cal_year", "cal_month", "cal_day", "country", "city"],
            mdx_measures=["revenue"],
            where_sql_clauses=[],
            model_slug="test_model",
            measures_meta=[{"name": "revenue", "default_agg": "sum"}],
            hierarchies=_two_hierarchies(),
            measure_canonical={"revenue": "revenue"},
        )
        assert len(queries) == 11

    def test_detail_combo_is_skipped(self):
        """The all-detail combination (finest grain on both hierarchies) is not generated."""
        queries = build_multi_subtotal_queries(
            mdx_dims=["cal_year", "cal_month", "cal_day", "country", "city"],
            mdx_measures=["revenue"],
            where_sql_clauses=[],
            model_slug="test_model",
            measures_meta=[{"name": "revenue", "default_agg": "sum"}],
            hierarchies=_two_hierarchies(),
            measure_canonical={"revenue": "revenue"},
        )
        for q in queries:
            gph = q.grain_per_hierarchy
            assert gph is not None
            is_all_detail = (gph.get("Calendar") == 2 and gph.get("Region") == 1)
            assert not is_all_detail, "All-detail combo should be skipped"

    def test_grand_total_combo_exists(self):
        """All-All combo (both hierarchies at 'All' grain) produces 'Grand Total'."""
        queries = build_multi_subtotal_queries(
            mdx_dims=["cal_year", "cal_month", "cal_day", "country", "city"],
            mdx_measures=["revenue"],
            where_sql_clauses=[],
            model_slug="test_model",
            measures_meta=[{"name": "revenue", "default_agg": "sum"}],
            hierarchies=_two_hierarchies(),
            measure_canonical={"revenue": "revenue"},
        )
        gt = [q for q in queries if q.level_name == "Grand Total"]
        assert len(gt) == 1
        assert gt[0].grain_per_hierarchy == {"Calendar": -1, "Region": -1}
        assert gt[0].dim_cols == []

    def test_grain_per_hierarchy_set_on_every_query(self):
        queries = build_multi_subtotal_queries(
            mdx_dims=["cal_year", "cal_month", "cal_day", "country", "city"],
            mdx_measures=["revenue"],
            where_sql_clauses=[],
            model_slug="test_model",
            measures_meta=[{"name": "revenue", "default_agg": "sum"}],
            hierarchies=_two_hierarchies(),
            measure_canonical={"revenue": "revenue"},
        )
        for q in queries:
            assert q.grain_per_hierarchy is not None
            assert "Calendar" in q.grain_per_hierarchy
            assert "Region" in q.grain_per_hierarchy

    def test_calendar_year_region_detail_dims(self):
        """Calendar=Year, Region=detail should have [cal_year, country, city]."""
        queries = build_multi_subtotal_queries(
            mdx_dims=["cal_year", "cal_month", "cal_day", "country", "city"],
            mdx_measures=["revenue"],
            where_sql_clauses=[],
            model_slug="test_model",
            measures_meta=[{"name": "revenue", "default_agg": "sum"}],
            hierarchies=_two_hierarchies(),
            measure_canonical={"revenue": "revenue"},
        )
        match = [q for q in queries
                 if q.grain_per_hierarchy == {"Calendar": 0, "Region": 1}]
        assert len(match) == 1
        assert set(match[0].dim_cols) == {"cal_year", "country", "city"}

    def test_calendar_all_region_country_dims(self):
        """Calendar=All, Region=Country should have [country]."""
        queries = build_multi_subtotal_queries(
            mdx_dims=["cal_year", "cal_month", "cal_day", "country", "city"],
            mdx_measures=["revenue"],
            where_sql_clauses=[],
            model_slug="test_model",
            measures_meta=[{"name": "revenue", "default_agg": "sum"}],
            hierarchies=_two_hierarchies(),
            measure_canonical={"revenue": "revenue"},
        )
        match = [q for q in queries
                 if q.grain_per_hierarchy == {"Calendar": -1, "Region": 0}]
        assert len(match) == 1
        assert match[0].dim_cols == ["country"]

    def test_non_hierarchy_dims_preserved(self):
        """A non-hierarchy dim like 'product' appears in all queries."""
        queries = build_multi_subtotal_queries(
            mdx_dims=["product", "cal_year", "cal_month", "cal_day", "country", "city"],
            mdx_measures=["revenue"],
            where_sql_clauses=[],
            model_slug="test_model",
            measures_meta=[{"name": "revenue", "default_agg": "sum"}],
            hierarchies=_two_hierarchies(),
            measure_canonical={"revenue": "revenue"},
        )
        for q in queries:
            assert "product" in q.dim_cols

    def test_sql_contains_correct_group_by(self):
        """Each query's SQL has GROUP BY matching its dim_cols."""
        queries = build_multi_subtotal_queries(
            mdx_dims=["cal_year", "cal_month", "cal_day", "country", "city"],
            mdx_measures=["revenue"],
            where_sql_clauses=[],
            model_slug="test_model",
            measures_meta=[{"name": "revenue", "default_agg": "sum"}],
            hierarchies=_two_hierarchies(),
            measure_canonical={"revenue": "revenue"},
        )
        for q in queries:
            if q.dim_cols:
                assert "GROUP BY" in q.sql
                for dim in q.dim_cols:
                    assert f'"{dim}"' in q.sql
            else:
                assert "GROUP BY" not in q.sql

    def test_where_clauses_propagated(self):
        queries = build_multi_subtotal_queries(
            mdx_dims=["cal_year", "cal_month", "cal_day", "country", "city"],
            mdx_measures=["revenue"],
            where_sql_clauses=['"status" = \'active\''],
            model_slug="test_model",
            measures_meta=[{"name": "revenue", "default_agg": "sum"}],
            hierarchies=_two_hierarchies(),
            measure_canonical={"revenue": "revenue"},
        )
        for q in queries:
            assert '"status"' in q.sql

    def test_count_distinct_preserved(self):
        queries = build_multi_subtotal_queries(
            mdx_dims=["cal_year", "cal_month", "cal_day", "country", "city"],
            mdx_measures=["unique_customers"],
            where_sql_clauses=[],
            model_slug="test_model",
            measures_meta=[{"name": "unique_customers", "default_agg": "count_distinct"}],
            hierarchies=_two_hierarchies(),
            measure_canonical={"unique_customers": "unique_customers"},
        )
        for q in queries:
            assert 'COUNT(DISTINCT "unique_customers")' in q.sql

    def test_label_includes_hierarchy_names(self):
        """Non-detail, non-grand-total combos have labels like 'Calendar:Year x Region:Country'."""
        queries = build_multi_subtotal_queries(
            mdx_dims=["cal_year", "cal_month", "cal_day", "country", "city"],
            mdx_measures=["revenue"],
            where_sql_clauses=[],
            model_slug="test_model",
            measures_meta=[{"name": "revenue", "default_agg": "sum"}],
            hierarchies=_two_hierarchies(),
            measure_canonical={"revenue": "revenue"},
        )
        match = [q for q in queries
                 if q.grain_per_hierarchy == {"Calendar": 0, "Region": 0}]
        assert len(match) == 1
        assert "Calendar:Year" in match[0].level_name
        assert "Region:Country" in match[0].level_name


# ---- Multi-hierarchy LNE computation tests ----


# ---- Multi-hierarchy merge tests ----

class TestMergeMultiHierarchyResults:

    def _build_multi_scenario(self):
        """Build a complete multi-hierarchy scenario with detail + subtotal results."""
        hierarchies = _two_hierarchies()
        detail_rows = [
            {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-15",
             "country": "US", "city": "NYC", "revenue": 100},
            {"cal_year": "2024", "cal_month": "2024-02", "cal_day": "2024-02-15",
             "country": "US", "city": "NYC", "revenue": 200},
            {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-15",
             "country": "DE", "city": "Berlin", "revenue": 50},
        ]
        detail_result = GrainResult(
            query=GrainQuery(
                sql="", protocol="jdbc", grain_ordinal=3,
                level_name="detail",
                dim_cols=["cal_year", "cal_month", "cal_day", "country", "city"],
                grain_per_hierarchy={"Calendar": 2, "Region": 1},
            ),
            columns=["cal_year", "cal_month", "cal_day", "country", "city", "revenue"],
            rows=detail_rows,
        )

        subtotal_results = [
            GrainResult(
                query=GrainQuery(
                    sql="", protocol="jdbc", grain_ordinal=1,
                    level_name="Calendar:Year",
                    dim_cols=["cal_year", "country", "city"],
                    grain_per_hierarchy={"Calendar": 0, "Region": 1},
                ),
                columns=["cal_year", "country", "city", "revenue"],
                rows=[
                    {"cal_year": "2024", "country": "US", "city": "NYC", "revenue": 300},
                    {"cal_year": "2024", "country": "DE", "city": "Berlin", "revenue": 50},
                ],
            ),
            GrainResult(
                query=GrainQuery(
                    sql="", protocol="jdbc", grain_ordinal=0,
                    level_name="Region:Country",
                    dim_cols=["cal_year", "cal_month", "cal_day", "country"],
                    grain_per_hierarchy={"Calendar": 2, "Region": 0},
                ),
                columns=["cal_year", "cal_month", "cal_day", "country", "revenue"],
                rows=[
                    {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-15",
                     "country": "US", "revenue": 100},
                    {"cal_year": "2024", "cal_month": "2024-02", "cal_day": "2024-02-15",
                     "country": "US", "revenue": 200},
                    {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-15",
                     "country": "DE", "revenue": 50},
                ],
            ),
            GrainResult(
                query=GrainQuery(
                    sql="", protocol="jdbc", grain_ordinal=-1,
                    level_name="Calendar:Year x Region:Country",
                    dim_cols=["cal_year", "country"],
                    grain_per_hierarchy={"Calendar": 0, "Region": 0},
                ),
                columns=["cal_year", "country", "revenue"],
                rows=[
                    {"cal_year": "2024", "country": "US", "revenue": 300},
                    {"cal_year": "2024", "country": "DE", "revenue": 50},
                ],
            ),
            GrainResult(
                query=GrainQuery(
                    sql="", protocol="jdbc", grain_ordinal=-2,
                    level_name="Grand Total",
                    dim_cols=[],
                    grain_per_hierarchy={"Calendar": -1, "Region": -1},
                ),
                columns=["revenue"],
                rows=[{"revenue": 350}],
            ),
        ]

        return hierarchies, detail_result, subtotal_results

    def test_all_rows_preserved(self):
        hierarchies, detail, subtotals = self._build_multi_scenario()
        _, rows = merge_multi_hierarchy_results(detail, subtotals, hierarchies)
        expected_count = len(detail.rows) + sum(len(sr.rows) for sr in subtotals)
        assert len(rows) == expected_count

    def test_per_hierarchy_grain_tags_present(self):
        hierarchies, detail, subtotals = self._build_multi_scenario()
        _, rows = merge_multi_hierarchy_results(detail, subtotals, hierarchies)
        for row in rows:
            assert SUBTOTAL_GRAIN_PREFIX + "Calendar" in row
            assert SUBTOTAL_GRAIN_PREFIX + "Region" in row

    def test_detail_rows_tagged_with_finest_grain(self):
        hierarchies, detail, subtotals = self._build_multi_scenario()
        _, rows = merge_multi_hierarchy_results(detail, subtotals, hierarchies)
        detail_rows = [r for r in rows if r[SUBTOTAL_LEVEL_KEY] == "detail"]
        for r in detail_rows:
            assert r[SUBTOTAL_GRAIN_PREFIX + "Calendar"] == 2
            assert r[SUBTOTAL_GRAIN_PREFIX + "Region"] == 1

    def test_grand_total_first_in_sort(self):
        hierarchies, detail, subtotals = self._build_multi_scenario()
        _, rows = merge_multi_hierarchy_results(detail, subtotals, hierarchies)
        assert rows[0][SUBTOTAL_LEVEL_KEY] == "Grand Total"

    def test_column_order(self):
        """Columns: non-hier dims + all hier dims (Calendar then Region) + measures."""
        hierarchies, detail, subtotals = self._build_multi_scenario()
        columns, _ = merge_multi_hierarchy_results(detail, subtotals, hierarchies)
        assert columns == [
            "cal_year", "cal_month", "cal_day", "country", "city", "revenue",
        ]

    def test_country_subtotal_precedes_its_cities(self):
        """Within the same calendar grain, country subtotal sorts before city details (top-of-group)."""
        hierarchies, detail, subtotals = self._build_multi_scenario()
        _, rows = merge_multi_hierarchy_results(detail, subtotals, hierarchies)

        us_detail_indices = [
            i for i, r in enumerate(rows)
            if r.get("country") == "US" and r[SUBTOTAL_LEVEL_KEY] == "detail"
        ]
        us_country_sub_indices = [
            i for i, r in enumerate(rows)
            if r.get("country") == "US"
            and r.get(SUBTOTAL_GRAIN_PREFIX + "Region") == 0
            and r.get(SUBTOTAL_GRAIN_PREFIX + "Calendar") == 2
        ]
        assert us_detail_indices and us_country_sub_indices
        for sub_idx in us_country_sub_indices:
            related_details = [
                d for d in us_detail_indices
                if rows[d].get("cal_day") == rows[sub_idx].get("cal_day")
            ]
            for d_idx in related_details:
                assert sub_idx < d_idx

    def test_year_subtotal_precedes_its_own_detail_months(self):
        """Place each year's subtotal at its first matching detail row."""
        hierarchies, detail, subtotals = self._build_multi_scenario()
        _, rows = merge_multi_hierarchy_results(detail, subtotals, hierarchies)

        year_sub_indices = [
            i for i, r in enumerate(rows)
            if r.get(SUBTOTAL_GRAIN_PREFIX + "Calendar") == 0
            and r.get("cal_year") == "2024"
        ]
        detail_indices = [
            i for i, r in enumerate(rows)
            if r[SUBTOTAL_LEVEL_KEY] == "detail"
            and r.get("cal_year") == "2024"
        ]
        assert sorted(rows[index][SUBTOTAL_LEVEL_KEY] for index in year_sub_indices) == [
            "Calendar:Year", "Calendar:Year",
            "Calendar:Year x Region:Country", "Calendar:Year x Region:Country",
        ]
        assert [rows[index]["city"] for index in detail_indices] == ["NYC", "NYC", "Berlin"]
        for subtotal_index in year_sub_indices:
            subtotal = rows[subtotal_index]
            related = [
                index for index in detail_indices
                if all(rows[index].get(key) == subtotal[key] for key in ("country", "city") if key in subtotal)
            ]
            assert related and subtotal_index < min(related)

    def test_empty_subtotals_returns_detail_only(self):
        hierarchies = _two_hierarchies()
        detail_rows = [
            {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-15",
             "country": "US", "city": "NYC", "revenue": 100},
        ]
        detail_result = GrainResult(
            query=GrainQuery(
                sql="", protocol="jdbc", grain_ordinal=3,
                level_name="detail",
                dim_cols=["cal_year", "cal_month", "cal_day", "country", "city"],
                grain_per_hierarchy={"Calendar": 2, "Region": 1},
            ),
            columns=["cal_year", "cal_month", "cal_day", "country", "city", "revenue"],
            rows=detail_rows,
        )
        _, rows = merge_multi_hierarchy_results(detail_result, [], hierarchies)
        assert len(rows) == 1
        assert rows[0][SUBTOTAL_LEVEL_KEY] == "detail"


@pytest.mark.parametrize(("ranked", "expected"), [
    # Loss sells only in the second channel, so the detail meets it last.
    (False, ["EU", "Loss", "US", None]),
    # A detail in another order, here a ranking, keeps it.
    (True, ["US", None, "EU", "Loss"]),
])
def test_a_member_missing_under_the_first_column_keeps_its_place(ranked, expected):
    """Bug-19541: a member's place does not depend on where it has values."""
    channel, region = _two_hierarchies()
    channel.levels, region.levels = channel.levels[:1], region.levels[:1]
    col, row = channel.levels[0].dim_name, region.levels[0].dim_name
    online = ["US", None, "EU"] if ranked else ["EU", "US", None]
    detail = GrainResult(
        GrainQuery("", "jdbc", 0, "detail", [col, row]), [col, row, "value"],
        [{col: "Online", row: member, "value": 1} for member in online]
        + [{col: "Store", row: member, "value": 1} for member in ("EU", "Loss", "US")],
    )
    alone = GrainResult(
        GrainQuery("", "jdbc", 0, "region", [row], {channel.hierarchy_name: -1, region.hierarchy_name: 0}),
        [row, "value"], [{row: member, "value": 2} for member in ("EU", "Loss", "US", None)],
    )
    _, rows = merge_multi_hierarchy_results(detail, [alone], [channel, region])
    assert list(dict.fromkeys(line[row] for line in rows)) == expected


@pytest.mark.parametrize("multiple_axes", [False, True])
def test_rollups_keep_source_member_order_and_distinguish_null_from_empty(multiple_axes):
    """Bug-13692: rollups use the original typed members and their order."""
    first = _make_hierarchy()
    first.levels = first.levels[:2]
    parent, child = [level.dim_name for level in first.levels]
    detail_dims = [parent, child]
    hierarchy_map = {first.hierarchy_name: first.levels[0].ordinal}
    hierarchies = [first]
    if multiple_axes:
        other = _two_hierarchies()[1]
        hierarchies.append(other)
        hierarchy_map[other.hierarchy_name] = other.levels[-1].ordinal
        detail_dims += [level.dim_name for level in other.levels]
    source_members = ["10", "", "B", None, "2", "a"]

    peer = {column: "peer" for column in detail_dims[2:]}
    detail = GrainResult(
        GrainQuery("", "jdbc", 1, "detail", detail_dims),
        [*detail_dims, "value"],
        [{parent: value, child: "child", **peer, "value": 1} for value in source_members],
    )
    subtotal_dims = [parent, *detail_dims[2:]]
    group = GrainResult(
        GrainQuery("", "jdbc", 0, "parent", subtotal_dims, hierarchy_map),
        [*subtotal_dims, "value"],
        [{parent: value, **peer, "value": 2} for value in reversed(source_members)],
    )
    if multiple_axes:
        _, rows = merge_multi_hierarchy_results(detail, [group], hierarchies)
    else:
        _, rows = merge_grain_results(detail, [group], first)
    assert [(row[parent], row["value"]) for row in rows] == [
        (member, value) for member in source_members for value in (2, 1)
    ]


@pytest.mark.parametrize("wrapper", [
    "TopCount({}, 2, [Measures].[Amount])",
    "Filter({}, [Measures].[Amount] > 100)",
])
def test_axis_restrictions_do_not_add_rollup_coordinates(wrapper):
    """Bug-13696: a restricted axis cannot acquire tuples from a nested member set."""
    axis = wrapper.format("CrossJoin([a].[a].Members, [b].[b].Members)")
    assert detect_flat_attribute_rollups("", axis, {"a", "b"}) == []
    hierarchy = wrapper.format("[Calendar].[Calendar].Members")
    assert detect_subtotal_hierarchies(
        "", hierarchy, _make_hierarchy_meta(), _make_level_dim_map(),
    ) == []


# ---- Single-hierarchy regression under multi-hierarchy API ----

class TestSingleHierarchyRegression:

    def test_single_hierarchy_via_multi_api_produces_same_count(self):
        """Single Calendar hierarchy through build_multi_subtotal_queries matches build_subtotal_queries."""
        calendar = _make_calendar_hierarchy()
        canonical = {"revenue": "revenue"}
        meta = [{"name": "revenue", "default_agg": "sum"}]
        dims = ["cal_year", "cal_month", "cal_day"]

        single_queries = build_subtotal_queries(
            mdx_dims=dims,
            mdx_measures=["revenue"],
            where_sql_clauses=[],
            model_slug="m",
            measures_meta=meta,
            hierarchy=calendar,
            measure_canonical=canonical,
        )
        multi_queries = build_multi_subtotal_queries(
            mdx_dims=dims,
            mdx_measures=["revenue"],
            where_sql_clauses=[],
            model_slug="m",
            measures_meta=meta,
            hierarchies=[calendar],
            measure_canonical=canonical,
        )
        assert len(multi_queries) == len(single_queries)

    def test_single_hierarchy_multi_merge_preserves_all_rows(self):
        calendar = _make_calendar_hierarchy()
        detail_rows = [
            {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-15", "revenue": 100},
            {"cal_year": "2024", "cal_month": "2024-02", "cal_day": "2024-02-15", "revenue": 200},
        ]
        detail = GrainResult(
            query=GrainQuery(
                sql="", protocol="jdbc", grain_ordinal=2,
                level_name="detail",
                dim_cols=["cal_year", "cal_month", "cal_day"],
                grain_per_hierarchy={"Calendar": 2},
            ),
            columns=["cal_year", "cal_month", "cal_day", "revenue"],
            rows=detail_rows,
        )
        subtotals = [
            GrainResult(
                query=GrainQuery(
                    sql="", protocol="jdbc", grain_ordinal=1,
                    level_name="Calendar:Month",
                    dim_cols=["cal_year", "cal_month"],
                    grain_per_hierarchy={"Calendar": 1},
                ),
                columns=["cal_year", "cal_month", "revenue"],
                rows=[
                    {"cal_year": "2024", "cal_month": "2024-01", "revenue": 100},
                    {"cal_year": "2024", "cal_month": "2024-02", "revenue": 200},
                ],
            ),
            GrainResult(
                query=GrainQuery(
                    sql="", protocol="jdbc", grain_ordinal=0,
                    level_name="Calendar:Year",
                    dim_cols=["cal_year"],
                    grain_per_hierarchy={"Calendar": 0},
                ),
                columns=["cal_year", "revenue"],
                rows=[{"cal_year": "2024", "revenue": 300}],
            ),
            GrainResult(
                query=GrainQuery(
                    sql="", protocol="jdbc", grain_ordinal=-1,
                    level_name="Grand Total",
                    dim_cols=[],
                    grain_per_hierarchy={"Calendar": -1},
                ),
                columns=["revenue"],
                rows=[{"revenue": 300}],
            ),
        ]
        columns, rows = merge_multi_hierarchy_results(
            detail, subtotals, [calendar],
        )
        assert len(rows) == 6
        assert rows[0][SUBTOTAL_LEVEL_KEY] == "Grand Total"
        assert rows[1].get(SUBTOTAL_GRAIN_PREFIX + "Calendar") == 0

    def test_single_hierarchy_multi_merge_sort_matches_single(self):
        """Sort order from multi-merge with one hierarchy produces same relative ordering as single merge."""
        calendar = _make_calendar_hierarchy()
        detail_rows = [
            {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-15", "revenue": 100},
            {"cal_year": "2024", "cal_month": "2024-01", "cal_day": "2024-01-31", "revenue": 200},
            {"cal_year": "2024", "cal_month": "2024-02", "cal_day": "2024-02-15", "revenue": 300},
        ]

        detail_single = GrainResult(
            query=GrainQuery(
                sql="", protocol="jdbc", grain_ordinal=2,
                level_name="Day",
                dim_cols=["cal_year", "cal_month", "cal_day"],
            ),
            columns=["cal_year", "cal_month", "cal_day", "revenue"],
            rows=detail_rows,
        )
        detail_multi = GrainResult(
            query=GrainQuery(
                sql="", protocol="jdbc", grain_ordinal=2,
                level_name="detail",
                dim_cols=["cal_year", "cal_month", "cal_day"],
                grain_per_hierarchy={"Calendar": 2},
            ),
            columns=["cal_year", "cal_month", "cal_day", "revenue"],
            rows=detail_rows,
        )

        subtotal_rows_month = [
            {"cal_year": "2024", "cal_month": "2024-01", "revenue": 300},
            {"cal_year": "2024", "cal_month": "2024-02", "revenue": 300},
        ]
        subtotal_rows_year = [{"cal_year": "2024", "revenue": 600}]
        subtotal_rows_gt = [{"revenue": 600}]

        subs_single = [
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=1,
                                 level_name="Month", dim_cols=["cal_year", "cal_month"]),
                columns=["cal_year", "cal_month", "revenue"], rows=subtotal_rows_month,
            ),
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=0,
                                 level_name="Year", dim_cols=["cal_year"]),
                columns=["cal_year", "revenue"], rows=subtotal_rows_year,
            ),
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=-1,
                                 level_name="Grand Total", dim_cols=[]),
                columns=["revenue"], rows=subtotal_rows_gt,
            ),
        ]
        subs_multi = [
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=1,
                                 level_name="Calendar:Month", dim_cols=["cal_year", "cal_month"],
                                 grain_per_hierarchy={"Calendar": 1}),
                columns=["cal_year", "cal_month", "revenue"], rows=subtotal_rows_month,
            ),
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=0,
                                 level_name="Calendar:Year", dim_cols=["cal_year"],
                                 grain_per_hierarchy={"Calendar": 0}),
                columns=["cal_year", "revenue"], rows=subtotal_rows_year,
            ),
            GrainResult(
                query=GrainQuery(sql="", protocol="jdbc", grain_ordinal=-1,
                                 level_name="Grand Total", dim_cols=[],
                                 grain_per_hierarchy={"Calendar": -1}),
                columns=["revenue"], rows=subtotal_rows_gt,
            ),
        ]

        _, rows_single = merge_grain_results(detail_single, subs_single, calendar)
        _, rows_multi = merge_multi_hierarchy_results(
            detail_multi, subs_multi, [calendar],
        )

        levels_single = [r[SUBTOTAL_LEVEL_KEY] for r in rows_single]
        levels_multi = [r[SUBTOTAL_LEVEL_KEY] for r in rows_multi]

        normalized_single = [
            "detail" if l == "Day" else l for l in levels_single
        ]
        normalized_multi = [
            l.replace("Calendar:", "") if l.startswith("Calendar:") else l
            for l in levels_multi
        ]
        assert normalized_single == normalized_multi


# ---------------------------------------------------------------------------
# Bug-586 — Axis-aware subtotal hierarchy detection
# ---------------------------------------------------------------------------

class TestSubtotalHierarchyAxisDetection:

    HIER_META = [
        {
            "name": "Calendar",
            "levels": [
                {"name": "Year", "ordinal": 0},
                {"name": "Month", "ordinal": 1},
            ],
        },
        {
            "name": "Geography",
            "levels": [
                {"name": "Country", "ordinal": 0},
            ],
        },
    ]
    LEVEL_DIM_MAP = {
        "calendar": {"year": "year_dim", "month": "month_dim"},
        "geography": {"country": "country_dim"},
    }

    def test_both_on_row_axis(self):
        result = detect_subtotal_hierarchies(
            "", "[Calendar].[Calendar].Members CROSSJOIN [Geography].[Geography].Members",
            self.HIER_META, self.LEVEL_DIM_MAP,
        )
        assert len(result) == 2
        assert all(h.axis == 1 for h in result)

    def test_cross_axis_placement(self):
        result = detect_subtotal_hierarchies(
            "[Geography].[Geography].Members",
            "[Calendar].[Calendar].Members",
            self.HIER_META, self.LEVEL_DIM_MAP,
        )
        assert len(result) == 2
        geo = next(h for h in result if h.hierarchy_name == "Geography")
        cal = next(h for h in result if h.hierarchy_name == "Calendar")
        assert geo.axis == 0
        assert cal.axis == 1

    def test_single_on_columns(self):
        result = detect_subtotal_hierarchies(
            "[Calendar].[Calendar].Members", "",
            self.HIER_META, self.LEVEL_DIM_MAP,
        )
        assert len(result) == 1
        assert result[0].axis == 0

    def test_single_on_rows(self):
        result = detect_subtotal_hierarchies(
            "", "[Calendar].[Calendar].Members",
            self.HIER_META, self.LEVEL_DIM_MAP,
        )
        assert len(result) == 1
        assert result[0].axis == 1

    def test_default_axis_is_row(self):
        h = SubtotalHierarchy(
            hierarchy_name="Test", mdx_dim_name="D", mdx_hier_name="H",
            levels=[SubtotalLevel(name="L", ordinal=0, dim_name="col")],
        )
        assert h.axis == 1
