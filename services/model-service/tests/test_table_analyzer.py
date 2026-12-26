"""Tests for shared.semantic.table_analyzer — measure-vs-dimension validation."""
import pytest
from unittest.mock import MagicMock

from shared.semantic.table_analyzer import (
    MeasureWarning,
    _classify_column,
    _has_low_cardinality,
    _validate_measure,
    analyze_table,
    validate_measures,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_col(
    name: str,
    data_type: str = "integer",
    cardinality: int | None = None,
    col_id: str = "col-1",
    is_primary_key: bool = False,
) -> MagicMock:
    col = MagicMock()
    col.id = col_id
    col.column_name = name
    col.data_type = data_type
    col.cardinality_estimate = cardinality
    col.is_primary_key = is_primary_key
    return col


def _make_table(
    columns: list,
    row_count: int | None = None,
    table_type: str = "fact",
    table_id: str = "tbl-1",
) -> MagicMock:
    tbl = MagicMock()
    tbl.id = table_id
    tbl.table_type = table_type
    tbl.row_count_estimate = row_count
    tbl.columns = columns
    return tbl


# ---------------------------------------------------------------------------
# _has_low_cardinality
# ---------------------------------------------------------------------------

class TestHasLowCardinality:
    def test_none_cardinality(self):
        assert _has_low_cardinality(None, 10000) is False

    def test_none_row_count(self):
        assert _has_low_cardinality(50, None) is False

    def test_zero_row_count(self):
        assert _has_low_cardinality(50, 0) is False

    def test_low_ratio_low_absolute(self):
        assert _has_low_cardinality(50, 100000) is True

    def test_low_ratio_high_absolute(self):
        assert _has_low_cardinality(200, 100000) is False

    def test_high_ratio(self):
        assert _has_low_cardinality(500, 1000) is False

    def test_boundary_ratio(self):
        # 100 / 10000 = 1% — NOT less than 1%, so False
        assert _has_low_cardinality(100, 10000) is False

    def test_just_under_ratio_boundary(self):
        # 99 / 10000 = 0.99% — less than 1% and <= 100, so True
        assert _has_low_cardinality(99, 10000) is True


# ---------------------------------------------------------------------------
# _classify_column
# ---------------------------------------------------------------------------

class TestClassifyColumn:
    """Column roles come from declared type, declared keys and cardinality.

    Bug-10645: the column name is never read.
    """

    def test_date_type(self):
        role, _ = _classify_column("created_at", "timestamp", None, None, "fact")
        assert role == "date_key"

    @pytest.mark.parametrize("name", ["vendor_id", "gender", "total_spend", "amount_pending", "order_date"])
    def test_names_never_decide_the_role(self, name):
        # The old date regex matched "end"/"_dt"/"date" in these names.
        assert _classify_column(name, "numeric", 50_000, 100_000, "fact")[0] == "measure"
        assert _classify_column(name, "varchar", 50, 100_000, "fact")[0] == "dimension"

    def test_declared_key_is_a_dimension(self):
        role, _ = _classify_column("x", "integer", None, None, "fact", is_key=True)
        assert role == "dimension"

    def test_numeric_in_fact_is_measure(self):
        role, _ = _classify_column("x", "numeric", None, None, "fact")
        assert role == "measure"

    def test_numeric_in_dim_table_is_dimension(self):
        role, _ = _classify_column("x", "decimal", None, None, "dim_aggregate")
        assert role == "dimension"

    def test_numeric_in_fact_low_cardinality_is_dimension(self):
        role, _ = _classify_column("x", "integer", 5, 100000, "fact")
        assert role == "dimension"

    def test_numeric_in_fact_high_cardinality_is_measure(self):
        role, _ = _classify_column("x", "float", 50000, 100000, "fact")
        assert role == "measure"

    def test_text_column(self):
        role, _ = _classify_column("description", "varchar", None, None, "fact")
        assert role == "dimension"

    def test_boolean_column(self):
        role, _ = _classify_column("is_active", "boolean", None, None, "fact")
        assert role == "ignore"


# ---------------------------------------------------------------------------
# _validate_measure
# ---------------------------------------------------------------------------

class TestValidateMeasure:
    """Measure-vs-dimension warnings from declared keys and cardinality."""

    def test_non_numeric_no_warning(self):
        w = _validate_measure("category", "varchar", None, None, "col-1")
        assert w is None

    def test_declared_key_high_severity(self):
        w = _validate_measure("x", "integer", None, None, "col-1", is_key=True)
        assert w is not None
        assert w.severity == "high"
        assert w.suggested_role == "dimension"

    def test_key_like_name_alone_no_warning(self):
        # Bug-10645: "_id"/"_code" in a name is not evidence of a key.
        assert _validate_measure("customer_id", "integer", 45000, 100000, "col-1") is None

    def test_low_cardinality_medium_severity(self):
        w = _validate_measure("flag_value", "integer", 5, 100000, "col-1")
        assert w is not None
        assert w.severity == "medium"
        assert "5 distinct values" in w.reason

    def test_high_cardinality_no_warning(self):
        w = _validate_measure("unit_price", "numeric", 50000, 100000, "col-1")
        assert w is None

    def test_declared_key_wins_over_cardinality(self):
        w = _validate_measure("x", "integer", 5, 100000, "col-1", is_key=True)
        assert w is not None
        assert w.severity == "high"


# ---------------------------------------------------------------------------
# validate_measures (integration with ModelTable mock)
# ---------------------------------------------------------------------------

class TestValidateMeasures:
    def test_warns_on_declared_primary_key(self):
        cols = [
            _make_col("customer_id", "integer", col_id="c1", is_primary_key=True),
            _make_col("total_amount", "numeric", col_id="c2"),
        ]
        table = _make_table(cols, row_count=50000)
        warnings = validate_measures(table, {"c1", "c2"})
        assert len(warnings) == 1
        assert warnings[0].column_name == "customer_id"
        assert warnings[0].severity == "high"

    def test_warns_on_declared_join_key(self):
        cols = [_make_col("store", "integer", cardinality=40000, col_id="c1")]
        table = _make_table(cols, row_count=50000)
        assert validate_measures(table, {"c1"}) == []
        warnings = validate_measures(table, {"c1"}, {"c1"})
        assert [w.severity for w in warnings] == ["high"]

    def test_no_warnings_for_clean_measures(self):
        cols = [
            _make_col("revenue", "numeric", cardinality=40000, col_id="c1"),
            _make_col("quantity", "integer", cardinality=500, col_id="c2"),
        ]
        table = _make_table(cols, row_count=50000)
        warnings = validate_measures(table, {"c1", "c2"})
        assert len(warnings) == 0

    def test_only_checks_listed_measures(self):
        cols = [
            _make_col("customer_id", "integer", col_id="c1", is_primary_key=True),
            _make_col("revenue", "numeric", col_id="c2"),
        ]
        table = _make_table(cols, row_count=50000)
        warnings = validate_measures(table, {"c2"})
        assert len(warnings) == 0

    def test_only_checks_the_selected_column_when_names_differ_by_case(self):
        cols = [
            _make_col("Store_ID", "integer", col_id="c1", is_primary_key=True),
            _make_col("store_id", "integer", col_id="c2"),
        ]
        table = _make_table(cols, row_count=50000)
        assert validate_measures(table, {"c2"}) == []
        assert [warning.column_id for warning in validate_measures(table, {"c1"})] == ["c1"]

    def test_low_cardinality_warning(self):
        cols = [
            _make_col("status_flag", "integer", cardinality=3, col_id="c1"),
        ]
        table = _make_table(cols, row_count=100000)
        warnings = validate_measures(table, {"c1"})
        assert len(warnings) == 1
        assert warnings[0].severity == "medium"

    def test_empty_measure_list(self):
        cols = [_make_col("revenue", "numeric", col_id="c1")]
        table = _make_table(cols, row_count=50000)
        warnings = validate_measures(table, set())
        assert len(warnings) == 0

    def test_no_columns_on_table(self):
        table = _make_table([], row_count=50000)
        warnings = validate_measures(table, {"c1"})
        assert len(warnings) == 0


class TestAnalyzeTableDeclaredMetadata:
    def test_join_key_and_single_date_anchor(self):
        tbl = _make_table([
            _make_col("vendor_id", "bigint", 40_000, col_id="c1"),
            _make_col("total_spend", "numeric", 40_000, col_id="c2"),
            _make_col("booked_on", "date", 300, col_id="c3"),
        ], row_count=100_000, table_type="fact")
        result = analyze_table(tbl, {"c1"})
        roles = {s.column_name: s.suggested_role for s in result.column_suggestions}
        assert roles == {"vendor_id": "ignore", "total_spend": "measure", "booked_on": "date_key"}
        assert result.potential_calendar_column == "booked_on"

    def test_several_date_columns_leave_the_anchor_to_the_modeller(self):
        tbl = _make_table([
            _make_col("created_at", "timestamp", col_id="c1"),
            _make_col("ordered_at", "timestamp", col_id="c2"),
        ], row_count=100, table_type="fact")
        assert analyze_table(tbl).potential_calendar_column is None


class TestFactTableTypeConstant:
    """Bug-8626 / L14. ``_classify_column``'s fact-vs-non-fact branches
    (lines checking ``table_type == "fact"`` / ``!= "fact"``) were converted
    to compare against ``shared.semantic.graph_order.FACT_TABLE_TYPE`` instead
    of a private ``"fact"`` literal, so this module cannot silently drift from
    the storage layer's own fact spelling the way ``pick_anchor_table`` and
    the anchor rule once did (Bug-8600). ``table_type`` here is a bare string
    parameter, not an ORM row, so the caller-side primitive is the constant —
    not ``is_fact_table``, which reads a ``.table_type`` attribute/key off a
    row and would silently return False if handed the string directly."""

    def test_constant_is_the_storage_layer_literal(self):
        from shared.semantic.graph_order import FACT_TABLE_TYPE

        assert FACT_TABLE_TYPE == "fact"

    def test_measure_like_column_is_a_measure_via_the_constant(self):
        from shared.semantic.graph_order import FACT_TABLE_TYPE

        role, _ = _classify_column(
            "total_revenue", "numeric", None, None, FACT_TABLE_TYPE
        )
        assert role == "measure"

    def test_measure_like_column_in_a_non_fact_table_is_a_dimension(self):
        role, _ = _classify_column(
            "total_revenue", "numeric", None, None, "dim_detail"
        )
        assert role == "dimension"

    def test_l14_r1_f1_analyze_table_already_fact_branch_uses_the_constant(self):
        """L14-R1-F1 (round-1 deep review). ``analyze_table``'s
        ``current_type == "fact"`` short-circuit (an alias of
        ``table.table_type``, itself a bare string, not a row) was missed by
        the initial L14 sweep and still compared against a private ``"fact"``
        literal after ``_classify_column`` had already been converted. Now
        reads ``FACT_TABLE_TYPE``. A table already typed as fact must take
        this exact branch (not the measure-ratio/date-column heuristic that
        also yields "fact") regardless of its columns, so an empty-column
        fact table is the discriminating case: no columns means no measures
        and no dates, so only the ``current_type == FACT_TABLE_TYPE`` branch
        can explain a "fact" result with high confidence and the
        "already classified" reasoning."""
        from shared.semantic.graph_order import FACT_TABLE_TYPE

        table = _make_table([], row_count=1000, table_type=FACT_TABLE_TYPE)
        result = analyze_table(table)

        assert result.suggested_table_type == "fact"
        assert result.confidence == "high"
        assert result.reasoning == "Table is already classified as fact."

    def test_l14_r1_f1_analyze_table_non_fact_type_does_not_take_the_shortcut(self):
        """Negative pairing for L14-R1-F1: a non-fact ``table_type`` with no
        columns has no measure/date signal either, so it must fall through
        to the "insufficient signal" default rather than the already-a-fact
        branch — proving the comparison is exact-match, not a truthy check."""
        table = _make_table([], row_count=1000, table_type="dim_detail")
        result = analyze_table(table)

        assert result.suggested_table_type == "dim_detail"
        assert result.reasoning != "Table is already classified as fact."


# ---------------------------------------------------------------------------
# Bug-9981: high-cardinality fact detail fields are not proposed as dimensions
# ---------------------------------------------------------------------------

class TestFactDetailFields:
    """Owner rule 2026-09-10: only low-cardinality fact attributes are proposed;
    both the distinct ratio and the distinct count decide."""

    @pytest.mark.parametrize("name,dtype,distinct", [
        ("merchant_name", "varchar", 99_980),
        ("payment_reference", "text", 100_000),     # plain text column
        ("account_number_masked", "varchar", 9_828),  # ratio < 10 %, count large
        ("counterparty_id", "bigint", 99_962),       # declared key
    ])
    def test_high_cardinality_fact_field_not_proposed(self, name, dtype, distinct):
        role, reason = _classify_column(
            name, dtype, distinct, 100_000, "fact", is_key=(dtype == "bigint"),
        )
        assert role == "ignore"
        assert "not proposed" in reason

    @pytest.mark.parametrize("name,distinct", [("status", 6), ("channel", 4)])
    def test_low_cardinality_fact_field_still_proposed(self, name, distinct):
        role, _ = _classify_column(name, "varchar", distinct, 100_000, "fact")
        assert role == "dimension"

    def test_large_list_with_tiny_ratio_still_proposed(self):
        # Ratio below 1 %: both signals must be high to suppress.
        role, _ = _classify_column("product_name", "varchar", 500, 10_000_000, "fact")
        assert role == "dimension"

    def test_same_field_in_dimension_table_still_proposed(self):
        role, _ = _classify_column("merchant_name", "varchar", 99_980, 100_000, "dim_detail")
        assert role == "dimension"

    def test_unknown_cardinality_keeps_type_suggestion(self):
        role, _ = _classify_column("merchant_name", "varchar", None, 100_000, "fact")
        assert role == "dimension"

    def test_analyze_table_marks_detail_field_ignore(self):
        tbl = _make_table([
            _make_col("merchant_name", "varchar", 99_980, col_id="c1"),
            _make_col("status", "varchar", 6, col_id="c2"),
            _make_col("amount", "numeric", 90_000, col_id="c3"),
        ], row_count=100_000, table_type="fact")
        roles = {s.column_name: s.suggested_role for s in analyze_table(tbl).column_suggestions}
        assert roles == {"merchant_name": "ignore", "status": "dimension", "amount": "measure"}
