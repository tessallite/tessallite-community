"""Read-only verification of calendar coverage and period values at a source."""
from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, timedelta

from fastapi import HTTPException

from shared.connector_qualify import is_date_anchor_type, quote_identifier, quote_table_ref, safe_ident, transpile_preview_sql
from shared.schemas.connection_type import normalize_connection_type
from shared.semantic.calendar_dialects import (
    CALENDAR_COLUMN_SETS, CalendarRowsSource, _render_lines, calendar_source,
)
from shared.semantic.calendar_types import DEFAULT_RETAIL_WEEK_PATTERN
from shared.source_executor import execute_source_sql

logger = logging.getLogger(__name__)

_DECLARED_PERIOD_SLOTS = (
    "year_column",
    "half_column",
    "quarter_column",
    "month_column",
    "week_column",
    "day_column",
)
_PRESERVED_MAPPING_SLOTS = (*_DECLARED_PERIOD_SLOTS, "year_caption_column")


async def _read_rows(db, connection, sql, columns, *, tenant_id):
    try:
        rows, _ = await execute_source_sql(
            connection, sql, tenant_session=db, tenant_slug=tenant_id, purpose="calendar_recertification",
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail="The calendar period values could not be verified.") from exc
    # Some connectors fold even quoted identifiers. These aliases are service-owned.
    rows = [{key.casefold(): value for key, value in row.items()} for row in rows]
    if any(columns - row.keys() for row in rows):
        raise ValueError("The source did not return the requested calendar columns.")
    return rows


async def calendar_answers(db, connection, name, *, tenant_id) -> bool:
    """Whether the source returns this calendar at all."""
    sql = transpile_preview_sql(
        normalize_connection_type(connection.connection_type),
        f"SELECT 1 AS {quote_identifier('postgresql', 'present')} FROM {quote_table_ref('postgresql', name)} LIMIT 1",
    )
    try:
        await _read_rows(db, connection, sql, {"present"}, tenant_id=tenant_id)
    except HTTPException:
        logger.warning("The deployed calendar %s cannot be read", name, exc_info=True)
        return False
    return True


def _as_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _as_timestamp(value) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    return datetime.fromisoformat(str(value))


async def verify_calendar_period_storage(
    db, connection, name, definition, physical, *, tenant_id, max_days,
    previous_location=None, verify_generated_periods=True,
):
    """Compare a bounded, populated calendar surface and its mapped keys with Generate or deployed storage."""
    kind = definition.get("calendar_type") or "standard"
    connector = normalize_connection_type(connection.connection_type)
    generated = CALENDAR_COLUMN_SETS.get(kind)
    if generated is None:
        raise ValueError("The saved calendar type is unsupported.")
    bound_repoint = previous_location is not None and not definition.get("autocreated")
    check_generated = verify_generated_periods and not (bound_repoint and kind != "fiscal")

    async def read_table(route, table_name, fields):
        selected = ", ".join(f"{expr} AS {quote_identifier('postgresql', field)}" for field, expr in fields.items())
        sql = transpile_preview_sql(
            normalize_connection_type(route.connection_type),
            f"SELECT {selected} FROM {quote_table_ref('postgresql', table_name)} LIMIT {max_days + 1}",
        )
        return await _read_rows(db, route, sql, fields.keys(), tenant_id=tenant_id)

    date_column = definition.get("date_column")
    if not date_column:
        if not bound_repoint or check_generated:
            raise ValueError("The saved calendar has no date mapping.")
        if not definition.get("year_column") or definition["year_column"] not in physical:
            raise ValueError("The saved calendar has no date or year mapping.")
        declared_slots = []
        projections = {}
        for slot in _PRESERVED_MAPPING_SLOTS:
            if not (mapped := definition.get(slot)):
                continue
            if mapped not in physical:
                raise ValueError(f"The saved {slot} mapping '{mapped}' is missing.")
            column = safe_ident(mapped)
            is_date_day = slot == "day_column" and is_date_anchor_type(physical[mapped].get("data_type"))
            if is_date_day:
                column = f"CAST({column} AS DATE)"
            projections[slot] = column
            declared_slots.append((slot, is_date_day))

        actual = await read_table(connection, name, projections)
        deployed = await read_table(*previous_location, projections)
        if not (1 <= len(actual) <= max_days):
            raise ValueError("The calendar has no verifiable period rows.")
        if not (1 <= len(deployed) <= max_days):
            raise ValueError("The deployed calendar has no verifiable period rows.")

        def key_counts(rows):
            counts = Counter()
            for row in rows:
                values = []
                for slot, is_date_day in declared_slots:
                    value = row[slot]
                    if value is None and slot in _DECLARED_PERIOD_SLOTS:
                        raise ValueError(f"The calendar has a null {slot} key.")
                    if is_date_day and value is not None:
                        value = _as_date(value).isoformat()
                    values.append(value)
                counts[tuple(values)] += 1
            return counts

        deployed_counts = key_counts(deployed)
        actual_counts = key_counts(actual)
        if any(actual_counts.get(key) != count for key, count in deployed_counts.items()):
            raise ValueError("The calendar does not preserve the deployed period keys.")
        return

    if date_column not in physical:
        raise ValueError("The saved calendar has no date mapping.")
    date_key = safe_ident(date_column)
    date_projection = {"date_key": f"CAST({date_key} AS DATE)"}
    deployed_projection = {**date_projection, "join_key": date_key}
    preserved_slots = []
    period_columns = []
    projections = dict(deployed_projection if previous_location is not None else date_projection)
    for slot in _PRESERVED_MAPPING_SLOTS:
        if not (mapped := definition.get(slot)):
            continue
        if mapped not in physical:
            raise ValueError(f"The saved {slot} mapping '{mapped}' is missing.")
        column = safe_ident(mapped)
        is_date_day = slot == "day_column" and is_date_anchor_type(physical[mapped].get("data_type"))
        if is_date_day:
            column = f"CAST({column} AS DATE)"
        # Manually bound calendars always preserve their deployed mapped values
        # regardless of whether the destination carries generated build evidence.
        preserve_deployed = previous_location is not None and (bound_repoint or slot in _DECLARED_PERIOD_SLOTS)
        if preserve_deployed:
            deployed_projection[slot] = column
            projections[slot] = column
            preserved_slots.append((slot, is_date_day))
        canonical = generated.get(slot)
        if (
            check_generated
            and canonical is not None
            and not (bound_repoint and kind == "fiscal" and slot == "week_column")
        ):
            projections[slot] = column
            period_columns.append((slot, "date_key" if is_date_day else canonical, mapped))

    actual = await read_table(connection, name, projections)
    min_days = 1 if bound_repoint else 2
    if not (min_days <= len(actual) <= max_days) or any(row["date_key"] is None for row in actual):
        raise ValueError("The calendar has no complete date range.")
    dates = [_as_date(row["date_key"]) for row in actual]
    start, end = min(dates), max(dates)
    span = (end - start).days + 1
    if len(set(dates)) != len(actual) or (not bound_repoint and span != len(actual)):
        raise ValueError("The calendar has missing or duplicate dates.")
    if check_generated and span > max_days:
        raise ValueError("The calendar date range is too wide to verify.")
    if previous_location is not None:
        deployed = await read_table(*previous_location, deployed_projection)
        if not (1 <= len(deployed) <= max_days) or any(
            row["date_key"] is None or row["join_key"] is None for row in deployed
        ):
            raise ValueError("The deployed calendar has no verifiable date range.")
        if any(row["join_key"] is None for row in actual):
            raise ValueError("The calendar has a null date join key.")

        def join_keys(rows):
            # Period calculations use a date. Joins may use the full timestamp.
            return {_as_date(row["date_key"]).isoformat(): _as_timestamp(row["join_key"]) for row in rows}

        required_keys = join_keys(deployed)
        if len(required_keys) != len(deployed) or not required_keys.items() <= join_keys(actual).items():
            raise ValueError("The calendar does not preserve the deployed date keys.")
        for slot, is_date_slot in preserved_slots:
            def slot_values(rows, *, _slot=slot, _is_date=is_date_slot):
                return {
                    _as_date(row["date_key"]).isoformat(): (
                        _as_date(row[_slot]).isoformat() if _is_date and row[_slot] is not None else row[_slot]
                    )
                    for row in rows
                }

            old_values = slot_values(deployed)
            new_values = slot_values(actual)
            if (slot in _DECLARED_PERIOD_SLOTS and None in new_values.values()) or not old_values.items() <= new_values.items():
                raise ValueError(f"The calendar does not preserve the deployed {slot} values.")
    if not check_generated:
        return
    # Generate requires two dates. A one-day bound calendar can still be
    # checked against its day in the smallest generated range.
    probe_start, probe_end = start, end
    if start == end:
        if end == date.max:
            probe_start -= timedelta(days=1)
        else:
            probe_end += timedelta(days=1)
    expected = calendar_source(
        connector, probe_start, probe_end, definition.get("fiscal_year_start_month") or 1, kind,
        retail_week_pattern=definition.get("retail_week_pattern") or DEFAULT_RETAIL_WEEK_PATTERN,
    )
    if isinstance(expected, CalendarRowsSource):
        expected_by_date = {day: dict(zip(expected.columns, (day, *keys))) for day, keys in expected.rows}
    else:
        # calendar_source already quotes its canonical output aliases in the
        # target dialect. Bind both result sets through the same label reader.
        expected_by_date = {
            _as_date(row["date_key"]).isoformat(): row for row in await _read_rows(
                db, connection,
                expected.cte_prefix + _render_lines(expected.select), set(expected.columns),
                tenant_id=tenant_id,
            )
        }
    if not {day.isoformat() for day in dates} <= expected_by_date.keys():
        raise ValueError("The calendar dates do not match the generated date range.")
    for row in actual:
        day = _as_date(row["date_key"]).isoformat()
        expected_row = expected_by_date[day]
        for slot, key, mapped in period_columns:
            if key == "date_key":
                value = _as_date(row[slot]).isoformat() if row[slot] is not None else None
                expected_value = day
            else:
                value = row[slot]
                expected_value = expected_row[key]
            if value != expected_value:
                raise ValueError(f"The saved {slot} mapping '{mapped}' has incompatible period values.")
