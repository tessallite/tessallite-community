"""Bug-10329: the round-trip build check (owner decision, route parity)."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from shared import aggregate_round_trip as rt
from shared.aggregate_round_trip import AggregateRoundTripMismatch, RoundTripCheck

ROWS = [
    {"region": "EMEA", "year": 2025, "amount__sum": Decimal("1250.75"), "amount__max": Decimal("900.25"),
     "__row_count__count": 3},
    {"region": "NA", "year": 2025, "amount__sum": Decimal("0.10"), "amount__max": Decimal("0.10"),
     "__row_count__count": 1},
    {"region": "APAC", "year": 2026, "amount__sum": None, "amount__max": None, "__row_count__count": 2},
]


def _check(coldefs, connector="snowflake", rows=ROWS):
    check = RoundTripCheck(coldefs, connector)

    async def batches():
        yield rows

    async def drain():
        return [b async for b in check.wrap(batches())]

    assert asyncio.run(drain()) == [rows]  # rows pass through unchanged
    return check


EXACT = [("region", "VARCHAR"), ("year", "NUMBER(38, 0)"), ("amount__sum", "NUMBER(38, 2)"),
         ("amount__max", "NUMBER(38, 2)"), ("__row_count__count", "NUMBER")]


def test_numeric_columns_are_totalled_and_text_is_ignored():
    check = _check(EXACT)
    assert set(check.columns) == {"year", "amount__sum", "amount__max", "__row_count__count"}
    assert check.columns["amount__sum"].total == Decimal("1250.85")
    assert check.rows == 3


def test_exact_store_passes_only_when_every_digit_survives():
    check = _check(EXACT)
    good = {"year": 6076, "amount__sum": Decimal("1250.85"), "amount__max": Decimal("900.35"),
            "__row_count__count": 6}
    check.verify(good, aggregate="agg_sales", stored_rows=check.rows, stored_fingerprint=check.fingerprint)
    # A store that kept whole numbers (the Bug-10329 defect): 1251 + 0 = 1251.
    rounded = {**good, "amount__sum": Decimal("1251"), "amount__max": Decimal("900")}
    with pytest.raises(AggregateRoundTripMismatch) as exc:
        check.verify(rounded, aggregate="agg_sales", stored_rows=check.rows, stored_fingerprint=check.fingerprint)
    assert "agg_sales" in str(exc.value) and "amount__sum" in str(exc.value)
    assert "answered from the source" in str(exc.value)


def test_floating_point_store_agrees_to_twelve_significant_digits():
    rows = [{"x": 0.1} for _ in range(1000)]
    check = _check([("x", "FLOAT64")], connector="bigquery", rows=rows)
    check.verify({"x": sum(r["x"] for r in rows)}, aggregate="agg",
                 stored_rows=check.rows, stored_fingerprint=check.fingerprint)  # 99.9999999999986
    with pytest.raises(AggregateRoundTripMismatch):
        check.verify({"x": 99.9}, aggregate="agg",
                     stored_rows=check.rows, stored_fingerprint=check.fingerprint)
    check = _check([("x", "FLOAT64")], connector="bigquery", rows=[{"x": 1234567890123.0}])
    check.verify({"x": 1234567890124.0}, aggregate="agg",
                 stored_rows=check.rows, stored_fingerprint=check.fingerprint)
    with pytest.raises(AggregateRoundTripMismatch):
        check.verify({"x": 1234567890130.0}, aggregate="agg",
                     stored_rows=check.rows, stored_fingerprint=check.fingerprint)


def test_nothing_stored_for_values_read_is_a_mismatch():
    check = _check(EXACT)
    with pytest.raises(AggregateRoundTripMismatch):
        check.verify({"year": 6076}, aggregate="agg",
                     stored_rows=check.rows, stored_fingerprint=check.fingerprint)


def test_the_check_reads_the_stored_totals_through_the_executor(monkeypatch):
    check = _check(EXACT)
    seen = {}

    class _Conn:
        async def fetch_batched(self, sql, batch_size):
            seen.setdefault("sql", []).append(sql)
            if "SUM(" in sql:
                yield [{"year": 6076, "amount__sum": Decimal("1250.85"),
                        "amount__max": Decimal("900.35"), "__row_count__count": 6}]
            else:
                yield ROWS

    @asynccontextmanager
    async def _open(conn, purpose, tenant_session=None):
        seen["purpose"] = purpose
        yield _Conn()

    import shared.source_executor as executor

    monkeypatch.setattr(executor, "open_source_connection", _open)
    target = SimpleNamespace(connection_type="snowflake")
    asyncio.run(rt.check_cross_database_build(target, check, "aggs", "agg_sales", aggregate="agg_sales"))
    assert seen["purpose"] == "aggregate_round_trip"
    assert any('SUM("amount__sum")' in sql for sql in seen["sql"])
    assert any('SELECT "region"' in sql and 'FROM "aggs"."agg_sales"' in sql for sql in seen["sql"])


@pytest.mark.parametrize(("path", "steps"), [
    ("services/optimizer/src/lifecycle/creator.py", (
        "round_trip.wrap(_source_batches())", "await check_cross_database_build(",
    )),
    # A refresh checks the staging table, before it replaces the serving one.
    ("services/scheduler/src/jobs/full_refresh.py", (
        "async def _validate_staging(", "await check_cross_database_build(",
        "await stream_to_staging_table(", "round_trip.wrap(_source_batches())",
        "validate_staging=_validate_staging",
    )),
])
def test_both_cross_database_build_paths_run_the_check(path, steps):
    """Every cross-database aggregate write (initial create and full refresh) streams
    through the check and verifies before the aggregate can be marked serving."""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / path).read_text()
    position = 0
    for step in steps:
        position = source.index(step, position) + len(step)


def test_totals_query_is_canonical_until_sent_to_bigquery(monkeypatch):
    check = _check([("amount__sum", "NUMERIC(31, 2)")], connector="bigquery",
                   rows=[{"amount__sum": Decimal("1.25")}])
    assert check.totals_sql('"p"."aggs"."t"') == 'SELECT SUM("amount__sum") AS "amount__sum" FROM "p"."aggs"."t"'
    seen = {}

    class _Conn:
        async def fetch_batched(self, sql, batch_size):
            seen.setdefault("sql", []).append(sql)
            yield [{"amount__sum": Decimal("1.25")}]

    @asynccontextmanager
    async def _open(conn, purpose, tenant_session=None):
        yield _Conn()

    import shared.source_executor as executor

    monkeypatch.setattr(executor, "open_source_connection", _open)
    asyncio.run(rt.check_cross_database_build(
        SimpleNamespace(connection_type="bigquery"), check, "aggs", "t",
        aggregate="t", target_project="p",
    ))
    assert seen["sql"] == [
        "SELECT SUM(`amount__sum`) AS `amount__sum` FROM `p`.`aggs`.`t`",
        "SELECT `amount__sum` FROM `p`.`aggs`.`t`",
    ]


@pytest.mark.parametrize("stored, expected", [
    ([{"key": "A", "amount": Decimal("11")}, {"key": "B", "amount": Decimal("19")}], "key/value"),
    ([{"key": "A", "amount": Decimal("20")}, {"key": "B", "amount": Decimal("10")}], "key/value"),
    ([{"key": "A", "amount": Decimal("30")}], "row count"),
    ([{"key": "A", "amount": Decimal("10")}, {"key": "A", "amount": Decimal("10")},
      {"key": "B", "amount": Decimal("20")}], "row count"),
    ([{"key": "A", "amount": None}, {"key": "B", "amount": Decimal("30")}], "key/value"),
])
def test_equal_sum_corruption_is_rejected_by_the_build_gate(monkeypatch, stored, expected):
    source = [{"key": "A", "amount": Decimal("10")}, {"key": "B", "amount": Decimal("20")}]
    check = _check([("key", "VARCHAR"), ("amount", "NUMERIC(18, 2)")], rows=source)

    class _Conn:
        async def fetch_batched(self, sql, batch_size):
            if "SUM(" in sql:
                yield [{"amount": sum((row["amount"] or 0 for row in stored), Decimal(0))}]
            else:
                yield stored

    @asynccontextmanager
    async def _open(conn, purpose, tenant_session=None):
        yield _Conn()

    import shared.source_executor as executor
    monkeypatch.setattr(executor, "open_source_connection", _open)
    with pytest.raises(AggregateRoundTripMismatch, match=expected):
        asyncio.run(rt.check_cross_database_build(
            SimpleNamespace(connection_type="snowflake"), check, "aggs", "t", aggregate="t",
        ))


def test_typed_rows_ignore_order_and_decimal_display_scale():
    check = _check([("key", "VARCHAR"), ("amount", "NUMERIC(38, 2)")], rows=[
        {"key": "A", "amount": Decimal("10.00")},
        {"key": "B", "amount": Decimal("20.0")},
    ])
    stored = [
        {"key": "B", "amount": Decimal("20.00")},
        {"key": "A", "amount": Decimal("10")},
    ]
    fingerprint = sum(check._row_fingerprint(row) for row in stored) % rt._FINGERPRINT_MODULUS
    check.verify({"amount": Decimal("30")}, aggregate="t", stored_rows=2,
                 stored_fingerprint=fingerprint)


def test_float_swap_between_keys_is_visible_at_binary_precision():
    check = _check([("key", "VARCHAR"), ("value", "DOUBLE PRECISION")], rows=[
        {"key": "A", "value": 1.000000000001},
        {"key": "B", "value": 1.000000000002},
    ])
    swapped = [
        {"key": "A", "value": 1.000000000002},
        {"key": "B", "value": 1.000000000001},
    ]
    fingerprint = sum(check._row_fingerprint(row) for row in swapped) % rt._FINGERPRINT_MODULUS
    with pytest.raises(AggregateRoundTripMismatch, match="key/value"):
        check.verify({"value": 2.000000000003}, aggregate="t", stored_rows=2,
                     stored_fingerprint=fingerprint)


def test_fixed_scale_target_rounds_a_float_without_hiding_exact_decimal_changes():
    check = _check([("key", "VARCHAR"), ("amount", "NUMERIC(10, 2)")], rows=[
        {"key": "A", "amount": 0.12345},
    ])
    assert check._row_fingerprint({"key": "A", "amount": Decimal("0.12")}) == check.fingerprint
    exact = _check([("amount", "NUMERIC(38, 2)")], rows=[
        {"amount": Decimal("1234567890123456789012345678901234.12")},
    ])
    assert exact._row_fingerprint({"amount": Decimal("1234567890123456789012345678901234.12")}) == exact.fingerprint
    assert exact._row_fingerprint({"amount": Decimal("1234567890123456789012345678901234.13")}) != exact.fingerprint


def test_declared_date_and_timestamp_types_normalize_driver_representations():
    check = _check([("day", "DATE"), ("instant", "TIMESTAMPTZ")], connector="postgresql", rows=[
        {"day": date(2026, 9, 28), "instant": datetime(2026, 9, 28, 12, tzinfo=timezone.utc)},
    ])
    assert check._row_fingerprint({"day": "2026-09-28", "instant": "2026-09-28T13:00:00+01:00"}) == check.fingerprint


def test_exact_totals_keep_every_digit_beyond_28():
    """Bug-10475: the default 28-digit context rounded the running total, so an
    unchanged 29-digit NUMERIC(38, 0) value and a cancelling sum were refused."""
    big = Decimal("12345678901234567890123456789")
    check = _check([("v", "NUMERIC(38, 0)")], "postgresql", rows=[{"v": big}])
    assert check.columns["v"].total == big
    check.verify({"v": big}, aggregate="agg", stored_rows=1, stored_fingerprint=check.fingerprint)

    rows = [{"v": Decimal("1E+28")}, {"v": Decimal(1)}, {"v": Decimal("-1E+28")}]
    check = _check([("v", "NUMERIC(38, 0)")], "postgresql", rows=rows)
    assert check.columns["v"].total == 1
    assert check.mismatches({"v": Decimal(1)}) == []
    assert check.mismatches({"v": Decimal(0)}) != []
