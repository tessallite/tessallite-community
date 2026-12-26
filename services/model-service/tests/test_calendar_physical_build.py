"""Calendar Generate builds its table outside the model definition lock.

Owner design 2026-11-07: check under the lock, build (DDL, then an idempotent
fill), attach under the lock after a re-check; reuse the table name when the
account can drop it, otherwise answer with a suggested ``<table>_<4 hex>``.
"""
from __future__ import annotations

import re
import asyncio
from contextlib import nullcontext
from datetime import date
from types import SimpleNamespace

import pytest
import sqlglot
from fastapi import HTTPException

from shared.semantic.calendar_build import emit_calendar_build
from shared.semantic.calendar_dialects import CALENDAR_TYPES
from src.api import calendar_storage
from src.api.calendar import _extend_generated_calendar, _generated_calendar_metadata
from src.api.calendar_physical import (
    CalendarBuildRequired,
    CalendarPlan,
    build_calendar_table,
    refuse_changed_plan,
    run_with_calendar_build,
    suggested_table_name,
)


class _PermissionDenied(Exception):
    sqlstate = "42501"


def _plan(*, exists: bool, replace: bool, start=date(2024, 1, 1), dialect="postgresql") -> CalendarPlan:
    return CalendarPlan(
        qualified_name="public.dim_date", dialect=dialect, calendar_type="standard",
        fiscal_year_start_month=1, start_date=start, end_date=date(2024, 1, 31),
        physical_exists=exists, replace=replace,
        build=emit_calendar_build(dialect, "public.dim_date", start, date(2024, 1, 31)),
    )


@pytest.mark.parametrize("dialect", ["snowflake", "postgresql"])
@pytest.mark.parametrize("calendar_type", sorted(CALENDAR_TYPES))
def test_generated_calendar_columns_match_registered_model_metadata(dialect, calendar_type):
    build = emit_calendar_build(dialect, "public.dim_date", date(2024, 1, 1),
                                date(2024, 1, 2), calendar_type=calendar_type)
    assert set(build.columns) == set(_generated_calendar_metadata(calendar_type))


@pytest.mark.parametrize("fold_quoted_identifiers", [False, True])
async def test_snowflake_recertification_checks_periods_with_driver_column_labels(
    monkeypatch, fold_quoted_identifiers,
):
    corrupt = False

    async def execute_as_snowflake(_connection, sql, **_kwargs):
        query = sqlglot.parse_one(sql, read="snowflake")
        aliases = [projection.args["alias"] for projection in query.expressions]
        labels = [
            alias.name.upper() if fold_quoted_identifiers or not alias.args.get("quoted") else alias.name
            for alias in aliases
        ]
        rows = []
        for day, year, period in [(date(2025, 3, 31), 2024, 12), (date(2025, 4, 1), 2025, 1)]:
            values = {
                "date_key": day, "year_column": year, "year_no": year,
                "month_column": period + int(corrupt), "fiscal_period_no": period,
            }
            rows.append({label: values.get(label.casefold()) for label in labels})
        return rows, labels

    monkeypatch.setattr(calendar_storage, "execute_source_sql", execute_as_snowflake)
    options = {
        "db": None, "connection": SimpleNamespace(connection_type="snowflake"),
        "name": "db.calendar.fin_cal", "tenant_id": "calendar-test", "max_days": 100,
        "definition": {
            "calendar_type": "fiscal", "fiscal_year_start_month": 4,
            "date_column": "business_day", "year_column": "fiscal_year", "month_column": "fiscal_period",
        },
        "physical": {
            "business_day": {"data_type": "date"}, "fiscal_year": {"data_type": "number"},
            "fiscal_period": {"data_type": "number"},
        },
    }
    await calendar_storage.verify_calendar_period_storage(**options)
    corrupt = True
    with pytest.raises(ValueError, match="month_column.*incompatible period values"):
        await calendar_storage.verify_calendar_period_storage(**options)


class _Source:
    """Records each script by its first keyword and fails on request."""

    def __init__(self, fail_on: dict[str, Exception] | None = None) -> None:
        self.ran: list[str] = []
        self.fail_on = dict(fail_on or {})

    async def __call__(self, script: str) -> None:
        verb = script.split(None, 1)[0]
        self.ran.append(verb)
        error = self.fail_on.pop(verb, None)
        if error is not None:
            raise error


@pytest.mark.asyncio
async def test_extension_refuses_a_legacy_standard_table_with_fiscal_periods():
    """Guard Bug-14542 and Bug-14005 against mixing fiscal and Gregorian keys."""
    calendar = SimpleNamespace(
        autocreated=True, date_column="date_key", dialect="postgresql",
        calendar_type="standard", fiscal_year_start_month=4,
    )
    connection = SimpleNamespace(connection_type="postgresql", config={"write_access": True})
    with pytest.raises(HTTPException, match="generated with a fiscal start") as failure:
        await _extend_generated_calendar(
            None, connection=connection, existing=calendar, name="public.dim_date",
            calendar_type="standard", fiscal_start=1, pattern=None, model_id=None,
            body=None, prebuilt=None, storage=None, current_user=None,
        )
    assert failure.value.status_code == 409


@pytest.mark.asyncio
async def test_new_table_is_created_then_filled():
    source = _Source()
    await build_calendar_table(_plan(exists=False, replace=False, dialect="hadoop_spark"), source)
    assert source.ran == ["CREATE", "INSERT"]


@pytest.mark.asyncio
async def test_same_shape_table_is_filled_in_place_without_a_drop():
    source = _Source()
    await build_calendar_table(_plan(exists=True, replace=False), source)
    assert source.ran == ["INSERT"]


@pytest.mark.asyncio
async def test_failed_in_place_fill_does_not_drop_existing_rows():
    source = _Source(fail_on={"INSERT": RuntimeError("statement timeout")})
    with pytest.raises(HTTPException) as failed:
        await build_calendar_table(_plan(exists=True, replace=False), source)
    assert failed.value.detail["code"] == "CALENDAR_BUILD_FAILED"
    assert source.ran == ["INSERT"]


@pytest.mark.asyncio
async def test_other_shape_table_is_dropped_before_the_build():
    source = _Source()
    await build_calendar_table(_plan(exists=True, replace=True), source)
    assert source.ran == ["DROP"]


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["bigquery", "snowflake"])
@pytest.mark.parametrize("replace", [False, True])
async def test_existing_table_on_nonrollback_source_is_never_changed(dialect, replace):
    source = _Source()
    with pytest.raises(HTTPException) as refused:
        await build_calendar_table(_plan(exists=True, replace=replace, dialect=dialect), source)
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "CALENDAR_REBUILD_REQUIRES_ROLLBACK"
    assert source.ran == []


@pytest.mark.asyncio
async def test_refused_drop_suggests_a_new_name_and_builds_nothing():
    source = _Source(fail_on={"DROP": _PermissionDenied("permission denied for table dim_date")})
    with pytest.raises(HTTPException) as refused:
        await build_calendar_table(_plan(exists=True, replace=True), source)
    assert refused.value.status_code == 409
    detail = refused.value.detail
    assert detail["code"] == "CALENDAR_DROP_NOT_PERMITTED"
    assert detail["table_name"] == "public.dim_date"
    assert re.fullmatch(r"public\.dim_date_[0-9a-f]{4}", detail["suggested_table_name"])
    assert source.ran == ["DROP"]


@pytest.mark.asyncio
async def test_failed_build_removes_the_partial_table_and_can_be_retried():
    source = _Source(fail_on={"MERGE": RuntimeError("statement timeout")})
    with pytest.raises(HTTPException) as failed:
        await build_calendar_table(_plan(exists=False, replace=False, dialect="bigquery"), source)
    assert failed.value.status_code == 502
    assert failed.value.detail["code"] == "CALENDAR_BUILD_FAILED"
    assert source.ran == ["CREATE", "MERGE", "DROP"]
    await build_calendar_table(_plan(exists=False, replace=False, dialect="bigquery"), source)
    assert source.ran[-2:] == ["CREATE", "MERGE"]


@pytest.mark.asyncio
async def test_losing_create_race_never_drops_the_winners_calendar():
    created = asyncio.Event()
    finish_fill = asyncio.Event()
    table_exists = False
    drops = 0

    async def winner(script: str) -> None:
        nonlocal table_exists
        if script.startswith("CREATE"):
            table_exists = True
            created.set()
        elif script.startswith("INSERT"):
            await finish_fill.wait()

    async def loser(script: str) -> None:
        nonlocal drops, table_exists
        if script.startswith("CREATE") and table_exists:
            raise RuntimeError("relation already exists")
        if script.startswith("DROP"):
            drops += 1
            table_exists = False

    plan = _plan(exists=False, replace=False, dialect="hadoop_spark")
    first = asyncio.create_task(build_calendar_table(plan, winner))
    try:
        await created.wait()
        with pytest.raises(HTTPException):
            await build_calendar_table(plan, loser)
        assert table_exists and drops == 0
    finally:
        finish_fill.set()
        await first


@pytest.mark.asyncio
async def test_runner_builds_between_the_check_and_the_attach():
    events: list[str] = []
    plan = _plan(exists=False, replace=False)

    async def attempt(prebuilt):
        if prebuilt is None:
            events.append("check")
            raise CalendarBuildRequired(plan, connection="frozen")
        events.append("attach")
        assert prebuilt is plan
        return "attached"

    def execute_for(needed):
        assert needed.connection == "frozen"
        assert needed.plan is plan

        async def run(_script: str) -> None:
            events.append("source write")
        return run

    assert await run_with_calendar_build(attempt, execute_for, guard=lambda _: nullcontext()) == "attached"
    assert events == ["check", "source write", "attach"]


@pytest.mark.asyncio
async def test_runner_passes_through_a_request_that_needs_no_build():
    async def attempt(prebuilt):
        assert prebuilt is None
        return "unchanged"

    assert await run_with_calendar_build(attempt, lambda _c: None, guard=lambda _: nullcontext()) == "unchanged"


def test_attach_refuses_when_the_calendar_changed_during_the_build():
    refuse_changed_plan(_plan(exists=False, replace=False), _plan(exists=True, replace=True))
    with pytest.raises(HTTPException) as changed:
        refuse_changed_plan(_plan(exists=False, replace=False), _plan(exists=False, replace=False, start=date(2023, 1, 1)))
    assert changed.value.status_code == 409
    assert changed.value.detail["code"] == "CALENDAR_CHANGED_DURING_BUILD"


def test_suggested_name_keeps_the_schema_and_adds_four_hex_characters():
    assert re.fullmatch(r"calendar_[0-9a-f]{4}", suggested_table_name("calendar"))
    assert re.fullmatch(r"proj\.sales\.calendar_[0-9a-f]{4}", suggested_table_name("proj.sales.calendar"))
