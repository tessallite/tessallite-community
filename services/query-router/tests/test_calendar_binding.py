"""Phase RA-1 — calendar resolution chain in the rewriter.

Covers the small surface in ``query_rewriter`` used to drive the
period-aware ``cal`` JOIN:

  - ``_build_calendar_columns``: CalendarTable → emitter dict.
  - ``_resolve_calendar_binding``: list of period-aware measures →
    CalendarTable, via ``Measure.calendar_model_table_id →
    ModelTable.calendar_table_id → CalendarTable``.
"""
from __future__ import annotations

import types
from unittest.mock import AsyncMock

import pytest

from src.rewrite.query_rewriter import (
    SemanticBindingError,
    _build_calendar_columns,
    _resolve_calendar_binding,
)
from src.rewrite.calendar_support import (
    _calendar_type_is_expression_capable,
    _resolve_hierarchy_calendar_rules,
)


def _calendar(**overrides):
    base = dict(
        table_name="dim_calendar",
        date_column="cal_date",
        year_column="cal_year",
        half_column=None,
        quarter_column="cal_quarter",
        month_column="cal_month",
        week_column="cal_week",
        day_column=None,
    )
    base.update(overrides)
    return types.SimpleNamespace(**base)


def _measure(calendar_model_table_id, resolved_calendar_id=None):
    return types.SimpleNamespace(
        model_id="model-1",
        calendar_model_table_id=calendar_model_table_id,
        resolved_calendar_id=resolved_calendar_id,
    )


@pytest.fixture
def published_calendar(monkeypatch):
    from src.rewrite import calendar_support

    def publish(*, aliases=None, calendars=None, hierarchies=()):
        shape = types.SimpleNamespace(
            tables_by_id={alias: {"calendar_table_id": calendar} for alias, calendar in (aliases or {}).items()},
            calendar_tables_by_id=calendars or {},
            hierarchy_rows=hierarchies,
        )
        monkeypatch.setattr(
            calendar_support, "resolve_calendar_serving_shape",
            AsyncMock(return_value=(calendar_support.SnapshotAuthority.DEPLOYED, shape)),
        )
        return AsyncMock()

    return publish


class TestBuildCalendarColumns:
    def test_skips_null_columns(self):
        cols = _build_calendar_columns(_calendar())
        assert cols == {
            "date": "cal_date",
            "year": "cal_year",
            "quarter": "cal_quarter",
            "month": "cal_month",
            "week": "cal_week",
        }
        assert "half" not in cols
        assert "day" not in cols

    def test_includes_half_and_day_when_present(self):
        cols = _build_calendar_columns(
            _calendar(half_column="cal_half", day_column="cal_day")
        )
        assert cols["half"] == "cal_half"
        assert cols["day"] == "cal_day"

    def test_empty_when_all_null(self):
        cols = _build_calendar_columns(
            _calendar(date_column=None, year_column=None, quarter_column=None,
                      month_column=None, week_column=None)
        )
        assert cols == {}


class TestResolveCalendarBinding:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("aliases,direct,pins", [
        ({"alias": "calendar"}, None, ["alias"]),
        ({"a": "calendar", "b": "calendar"}, None, ["a", "b"]),
        ({}, "calendar", [None]),
        ({"alias": None}, "calendar", ["alias"]),
    ])
    async def test_resolves_the_published_calendar(self, published_calendar, aliases, direct, pins):
        db = published_calendar(
            aliases=aliases, calendars={"calendar": {"table_name": "published_dates"}},
        )

        result = await _resolve_calendar_binding(db, [_measure(pin, direct) for pin in pins])

        assert result.table_name == "published_dates"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("aliases,pin", [({}, None), ({}, "missing"), ({"alias": None}, "alias")])
    async def test_no_calendar_binding(self, published_calendar, aliases, pin):
        db = published_calendar(aliases=aliases)

        assert await _resolve_calendar_binding(db, [_measure(pin)]) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("direct,pins", [(None, ["a", "b"]), ("calendar-a", ["b"])])
    async def test_conflicting_calendar_bindings(self, published_calendar, direct, pins):
        db = published_calendar(aliases={"a": "calendar-a", "b": "calendar-b"})

        with pytest.raises(SemanticBindingError, match="more than one calendar"):
            await _resolve_calendar_binding(db, [_measure(pin, direct) for pin in pins])


@pytest.mark.asyncio
@pytest.mark.parametrize("calendar, fiscal_start, expected", [
    ("fiscal", 4, ("fiscal", 4)),
    ("iso", None, ("iso_week", None)),
    (None, None, ("standard", None)),
])
async def test_calendar_rules_follow_published_hierarchy_id(published_calendar, calendar, fiscal_start, expected):
    hierarchies = [] if calendar is None else [{
        "id": "hierarchy", "calendar_type": calendar, "fiscal_year_start_month": fiscal_start,
    }]
    db = published_calendar(hierarchies=hierarchies)
    time_dim = types.SimpleNamespace(hierarchy_id="hierarchy")

    assert await _resolve_hierarchy_calendar_rules(db, time_dim, "model-1") == expected


class TestExpressionCapableHelper:
    """F-016-04 / F-016-09: the expression-vs-table decision."""

    def test_standard_fiscal_iso_thai_are_expression_capable(self):
        for t in ("standard", "fiscal", "iso_week", "thai_buddhist", None):
            assert _calendar_type_is_expression_capable(t) is True

    def test_legacy_iso_is_expression_capable(self):
        assert _calendar_type_is_expression_capable("iso") is True

    def test_retail_and_hijri_require_a_table(self):
        assert _calendar_type_is_expression_capable("retail_445") is False
        assert _calendar_type_is_expression_capable("hijri") is False
