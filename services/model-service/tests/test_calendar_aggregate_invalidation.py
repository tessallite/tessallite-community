"""F-016-01: a regenerated calendar must invalidate dependent aggregates.

A calendar regeneration shifts period boundaries, so any aggregate grouped at a
calendar-derived time grain now holds stale rows. ``_invalidate_time_grained_
aggregates`` flips each SERVABLE ("fresh") time-grained aggregate to
non-servable ("pending") with its prior status durably preserved, and hands
every dependent, whatever its status, to the one withdrawal path, which fences
a refresh already running (proved against PostgreSQL in
``tests/integration/test_fiscal_calendar_lifecycle_totals_db.py``).
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from shared.db.models import AggregateDefinition, Dimension, ModelColumn
from src.api.calendar import (
    _calendar_period_math_changed,
    _invalidate_time_grained_aggregates,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def withdrawn(monkeypatch):
    """Record the aggregates handed to the one withdrawal path."""
    calls = []

    async def withdraw(model_id, db, aggregates, **kwargs):
        calls.extend(aggregates)

    monkeypatch.setattr("src.api.calendar.withdraw_aggregates", withdraw)
    return calls


def _agg(*, grain, status="fresh", prior=None):
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        grain=grain,
        status=status,
        refresh_prior_status=prior,
    )


def _db(*, dependent_dim_names, aggregates):
    db = MagicMock()
    column_id = uuid.uuid4()
    dimensions = [types.SimpleNamespace(
        name=name, source_column_id=column_id, user_defined_attribute_id=None,
        is_time_dim=False,
    ) for name in dependent_dim_names]

    async def _execute(stmt):
        rows = {
            ModelColumn: [column_id] if dependent_dim_names else [],
            Dimension: dimensions,
            AggregateDefinition: aggregates,
        }.get(stmt.column_descriptions[0]["entity"], [])
        result = MagicMock()
        result.scalars.return_value.all.return_value = rows
        result.all.return_value = []
        return result

    db.execute = AsyncMock(side_effect=_execute)
    db.flush = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_calendar_dependent_aggregate_is_invalidated_without_the_time_flag(withdrawn):
    agg = _agg(grain=["month", "region"])
    db = _db(dependent_dim_names=["month", "year"], aggregates=[agg])

    n = await _invalidate_time_grained_aggregates(db, model_id=uuid.uuid4(), calendar_table_id=uuid.uuid4())

    assert n == 1
    assert agg.status == "pending"
    assert agg.refresh_prior_status == "fresh"
    assert withdrawn == [agg]


@pytest.mark.asyncio
async def test_dependent_aggregate_being_refreshed_is_withdrawn(withdrawn):
    # A running refresh holds the aggregate pending; it must still be fenced.
    refreshing = _agg(grain=["month"], status="pending", prior="fresh")
    disabled = _agg(grain=["Month"], status="disabled")
    db = _db(dependent_dim_names=["month"], aggregates=[refreshing, disabled])

    n = await _invalidate_time_grained_aggregates(db, model_id=uuid.uuid4(), calendar_table_id=uuid.uuid4())

    assert n == 2
    assert withdrawn == [refreshing, disabled]
    assert (refreshing.status, refreshing.refresh_prior_status) == ("pending", "fresh")
    assert disabled.status == "disabled"


@pytest.mark.asyncio
async def test_unrelated_grain_is_left_alone(withdrawn):
    agg = _agg(grain=["region", "product"])
    db = _db(dependent_dim_names=["month", "year"], aggregates=[agg])

    n = await _invalidate_time_grained_aggregates(db, model_id=uuid.uuid4(), calendar_table_id=uuid.uuid4())

    assert n == 0
    assert agg.status == "fresh"
    assert agg.refresh_prior_status is None
    assert withdrawn == []


@pytest.mark.asyncio
async def test_no_calendar_dependencies_means_no_invalidation():
    agg = _agg(grain=["month"])
    db = _db(dependent_dim_names=[], aggregates=[agg])

    n = await _invalidate_time_grained_aggregates(db, model_id=uuid.uuid4(), calendar_table_id=uuid.uuid4())

    assert n == 0
    assert agg.status == "fresh"


@pytest.mark.asyncio
async def test_prior_status_not_overwritten_when_already_set():
    # An aggregate already mid-refresh (prior recorded) keeps its durable prior.
    agg = _agg(grain=["month"], status="fresh", prior="disabled")
    db = _db(dependent_dim_names=["month"], aggregates=[agg])

    await _invalidate_time_grained_aggregates(db, model_id=uuid.uuid4(), calendar_table_id=uuid.uuid4())

    assert agg.status == "pending"
    assert agg.refresh_prior_status == "disabled"


# ---------------------------------------------------------------------------
# F-016-03: update_calendar (a BOUND calendar edit) must invalidate time-grained
# aggregates when the period math changes — not only auto-create.
# ---------------------------------------------------------------------------

def _cal(**fields):
    base = dict(
        calendar_type="standard",
        fiscal_year_start_month=1,
        date_column="d",
        year_column="y",
        quarter_column="q",
        month_column="m",
        week_column="w",
        half_column="h",
    )
    base.update(fields)
    return types.SimpleNamespace(**base)


class TestCalendarPeriodMathChanged:
    def test_calendar_type_change_triggers(self):
        assert _calendar_period_math_changed(_cal(), {"calendar_type": "fiscal"}) is True

    def test_fiscal_start_change_triggers(self):
        assert _calendar_period_math_changed(_cal(), {"fiscal_year_start_month": 4}) is True

    def test_period_column_remap_triggers(self):
        assert _calendar_period_math_changed(_cal(), {"year_column": "fiscal_year"}) is True

    def test_same_value_does_not_trigger(self):
        # Re-sending the stored value is not a change.
        assert _calendar_period_math_changed(_cal(), {"calendar_type": "standard"}) is False

    def test_unrelated_field_does_not_trigger(self):
        assert _calendar_period_math_changed(_cal(), {"display_name": "Renamed"}) is False

    def test_empty_update_does_not_trigger(self):
        assert _calendar_period_math_changed(_cal(), {}) is False
