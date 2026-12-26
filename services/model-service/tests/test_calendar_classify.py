"""Tests for calendar auto-registration from table classification."""
from unittest.mock import MagicMock


def _make_col(name: str, data_type: str = "varchar") -> MagicMock:
    col = MagicMock()
    col.column_name = name
    col.data_type = data_type
    return col


class TestDetectCalendarColumns:
    """_detect_calendar_columns maps calendar slots from declared types only.

    Bug-10644: column names never decide a slot. Integer period slots cannot be
    told apart by type and are left for the modeller; the date slot is filled
    only when exactly one date/timestamp column exists.
    """

    def _detect(self, columns):
        from src.api.calendar import _detect_calendar_columns
        return _detect_calendar_columns(columns)

    def test_names_never_decide_a_slot(self):
        cols = [
            _make_col("the_date", "date"),
            _make_col("fiscal_year", "integer"),
            _make_col("calendar_year", "integer"),
            _make_col("month_name", "text"),
            _make_col("month_of_year", "integer"),
            _make_col("weekday_name", "text"),
            _make_col("year_no", "integer"),
        ]
        result = self._detect(cols)
        assert result["date_column"] == "the_date"
        assert {k: v for k, v in result.items() if k != "date_column"} == {
            "year_column": None, "half_column": None, "quarter_column": None,
            "month_column": None, "week_column": None, "day_column": None,
        }

    def test_single_timestamp_column_is_the_date_slot(self):
        """Bug-16793: a time-of-day column does not occupy the date slot."""
        cols = [
            _make_col("dt", "timestamp"),
            _make_col("fiscal_year", "integer"),
            _make_col("clock_time", "TIME(6)"),
        ]
        from fastapi import HTTPException
        import pytest
        from src.api.calendar import _detect_calendar_columns, _validate_period_source_types

        assert self._detect(cols)["date_column"] == "dt"
        cols.append(_make_col("registered_at", "smalldatetime"))
        assert _detect_calendar_columns(cols, "sqlserver")["date_column"] == "registered_at"
        metadata = {col.column_name: {"data_type": col.data_type} for col in cols}
        with pytest.raises(HTTPException) as refusal:
            _validate_period_source_types({"date_column": "dt"}, metadata, "sqlserver")
        assert refusal.value.status_code == 400
        _validate_period_source_types({"date_column": "dt"}, metadata, "postgresql")

    def test_several_date_columns_leave_the_date_slot_for_the_modeller(self):
        cols = [_make_col("date_key", "date"), _make_col("week_start", "date")]
        assert self._detect(cols)["date_column"] is None

    def test_empty_columns_returns_all_none(self):
        result = self._detect([])
        assert all(v is None for v in result.values())
