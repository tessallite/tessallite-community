"""Periods chosen by a report filter, a slicer or a Timeline: known answers on PostgreSQL.

Rule (owner decision recorded on Bug-11016, eighth set): the value of a time
comparison is the base measure, with its own aggregation, computed over a
moved or extended set of rows. When a report filters a period field it does
not show, the filter chooses a set of members for each row of the report:

* an ordinary measure reads the rows of the chosen members;
* a counterpart kind reads the rows of their counterparts;
* a to-date kind reads the rows from the start of the parent member up to the
  last chosen member;
* a neighbour kind reads the chosen run of members, moved or extended, and
  needs an unbroken run;
* a selection that gives no defined set is the typed "no value" outcome.

Every query goes through the product's own parse -> bind -> source SQL path
and is EXECUTED on PostgreSQL. Every expectation is computed in
``_Selection`` from the rows a plain SQL statement reads from the source
tables, or by a plain SQL statement on those tables; neither looks at the
product's SQL.

Requires ``TESSALLITE_VERSIONING_DB_URL`` (``scripts/run-like-ci.sh
query-router`` provides it).

Test escape: a filter that kept several periods of a field not on the report
was refused, so no test stated what its value is.
Guard: this file. Tier: T3 (wrong numbers).
"""
from __future__ import annotations

from datetime import date as Date
from decimal import Decimal

import pytest

from period_members_fixture import KINDS, compile_source_sql
from period_members_oracle import CAL, FISCAL, UNIT, Oracle, close
from period_members_oracle import source  # noqa: F401  (fixture)
from src.rewrite.period_operations import (
    MIXED_MEMBERS_PREFIX,
    SELECTION_PREFIX,
    settle_period_members,
    unproven_counterpart_note,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_UNDEFINED = object()


def _sum(rows):
    return sum(r["amount"] for r in rows)


def _average(rows):
    return sum(r["amount"] for r in rows) / Decimal(len(rows))


def _customers(rows):
    return len({r["cust"] for r in rows})


class _Selection:
    """The rule for one report, applied to the source rows.

    ``path`` is the member path down to the deepest period field the report
    shows or filters; ``shown`` the period fields on the report; ``chosen``
    says whether a member (a dict of its path values) passes the filter.
    """

    def __init__(self, rows, path, shown, chosen, slice_fields=()):
        self.oracle = Oracle(rows, path)
        self.rows, self.fields = rows, [f for f, _ in path]
        self.units = [u for _, u in path]
        self.shown, self.slice_fields = shown, slice_fields
        self.members = sorted(self.oracle.first, key=lambda m: self.oracle.seq[m])
        self.by_seq = {self.oracle.seq[m]: m for m in self.members}
        groups: dict = {}
        for member in self.members:
            named = dict(zip(self.fields, member))
            if chosen(named):
                groups.setdefault(tuple(named[f] for f in shown), []).append(member)
        self.groups = groups
        self.slices = sorted({tuple(r[f] for f in slice_fields) for r in rows})

    def _rows(self, slice_, members):
        wanted = set(members)
        return [
            r for r in self.rows
            if tuple(r[f] for f in self.slice_fields) == slice_
            and self.oracle.member(r) in wanted
        ]

    def sets(self, kind, n, picked):
        """The member sets a kind reads, or ``_UNDEFINED``."""
        seq, ordered = self.oracle.seq, sorted(picked, key=lambda m: self.oracle.seq[m])
        last = ordered[-1]
        unbroken = seq[last] - seq[ordered[0]] + 1 == len(ordered)
        p = self.units.index(UNIT[kind]) if kind in UNIT else None
        if kind in ("ytd", "qtd", "mtd", "wtd", "period_to_date"):
            return [m for m in self.members if m[: p + 1] == last[: p + 1] and seq[m] <= seq[last]]
        if kind == "ytd_prior_year":
            other = self.oracle.counterpart(last, p)
            if other is None:
                return []
            return [m for m in self.members if m[: p + 1] == other[: p + 1] and seq[m] <= seq[other]]
        if kind in ("prior_year", "prior_quarter", "prior_month", "prior_week",
                    "same_period_last_year", "yoy_growth", "yoy_growth_pct", "cagr"):
            back = n if kind == "cagr" else 1
            found = [self.oracle.counterpart(m, p, back) for m in ordered]
            return [m for m in found if m is not None]
        if not unbroken:
            return _UNDEFINED
        if kind in ("lag", "pct_change"):
            return [self.by_seq[seq[m] - 1] for m in ordered if seq[m] - 1 in self.by_seq]
        if kind == "lead":
            return [self.by_seq[seq[m] + 1] for m in ordered if seq[m] + 1 in self.by_seq]
        if kind == "moving_avg_n" and len(ordered) > 1:
            return _UNDEFINED
        slot = self.oracle.slot
        return [m for m in self.members if slot(ordered[0]) - n < slot(m) <= slot(last)]

    def expected(self, kinds, value=_sum):
        """{(slice, shown values): {kind: value}} for every row of the report."""
        out: dict = {}
        for shown_values, picked in self.groups.items():
            for slice_ in self.slices:
                current = self._rows(slice_, picked)
                own = value(current) if current else None
                cell, reached = {"": own}, bool(current)
                for kind in kinds:
                    n = KINDS.get(kind)
                    members = self.sets(kind, n, picked)
                    if members is _UNDEFINED:
                        cell[kind] = _UNDEFINED
                        continue
                    rows = self._rows(slice_, members)
                    reached = reached or bool(rows)
                    moved = value(rows) if rows else None
                    if kind == "moving_avg_n" and rows:
                        periods = {self.oracle.member(r) for r in rows}
                        moved = sum(value(self._rows(slice_, [m])) for m in periods) / Decimal(len(periods))
                    if kind == "yoy_growth":
                        moved = None if moved is None or own is None else own - moved
                    elif kind in ("yoy_growth_pct", "pct_change"):
                        moved = None if not moved or own is None else (own - moved) / Decimal(moved)
                    elif kind == "cagr":
                        moved = (None if moved is None or moved <= 0 or own is None or own < 0
                                 else Decimal(float(own / Decimal(moved)) ** (1.0 / n)) - 1)
                    cell[kind] = moved
                if reached:
                    out[(slice_, shown_values)] = cell
        return out


async def _report(source, select, tail):
    sql = await compile_source_sql(f"SELECT {select} FROM shop {tail}", source.schema)
    return await source.run(sql)


async def _check(source, path, kinds, where, chosen, *, shown=(), slice_fields=(),
                 prefix="sales", base="sales", value=_sum):
    """One report whose periods are chosen by ``where``; every cell against the oracle."""
    fields = list(slice_fields) + list(shown)
    measures = [base] + [f"{prefix}_{kind}" for kind in kinds]
    select = ", ".join(fields + ([f"SUM({m}) AS {m}" for m in measures] if not fields else measures))
    tail = f"WHERE {where}" + (f" GROUP BY {', '.join(fields)}" if fields else "")
    answer = await _report(source, select, tail)
    expected = _Selection(source.rows, path, shown, chosen, slice_fields).expected(kinds, value)
    assert expected, "the selection chooses at least one member"
    by_cell = {}
    for row in answer:
        assert all(row[c] == 1 for c in row if c.startswith((MIXED_MEMBERS_PREFIX, SELECTION_PREFIX))), row
        cell = (tuple(row[f] for f in slice_fields), tuple(row[f] for f in shown))
        assert cell not in by_cell, f"row returned twice: {cell}"
        by_cell[cell] = row
    assert set(by_cell) == set(expected), sorted(set(by_cell) ^ set(expected), key=str)[:6]
    wrong = []
    for cell, values in expected.items():
        for kind, result in values.items():
            name = f"{prefix}_{kind}" if kind else base
            if not close(by_cell[cell][name], result):
                wrong.append((name, cell, by_cell[cell][name], result))
    assert not wrong, f"{len(wrong)} values differ from the source, first: {wrong[:6]}"
    return by_cell


_YEAR_KINDS = ["prior_year", "same_period_last_year", "yoy_growth", "yoy_growth_pct",
               "ytd", "period_to_date", "ytd_prior_year", "cagr"]


async def test_several_years_chosen_by_a_filter_count_as_the_period(source):
    cells = await _check(
        source, CAL[:1], _YEAR_KINDS, "y IN (2021, 2022)", lambda m: m["y"] in (2021, 2022),
    )
    # Second oracle: plain statements on the source table.
    plain = await source.run(
        f"SELECT SUM(amount) FILTER (WHERE EXTRACT(YEAR FROM d) IN (2021, 2022)) AS own, "
        f"SUM(amount) FILTER (WHERE EXTRACT(YEAR FROM d) IN (2020, 2021)) AS prior, "
        f"SUM(amount) FILTER (WHERE EXTRACT(YEAR FROM d) = 2022) AS to_date "
        f"FROM {source.schema}.sales"
    )
    row = cells[((), ())]
    assert row["sales"] == plain[0]["own"]
    assert row["sales_prior_year"] == plain[0]["prior"]
    assert row["sales_ytd"] == plain[0]["to_date"]
    assert row["sales_yoy_growth"] == plain[0]["own"] - plain[0]["prior"]


async def test_several_years_per_region(source):
    await _check(
        source, CAL[:1], _YEAR_KINDS, "y IN (2021, 2022, 2024)",
        lambda m: m["y"] in (2021, 2022, 2024), slice_fields=("region",),
    )


async def test_a_list_of_months_of_one_year(source):
    kinds = ["prior_year", "yoy_growth", "ytd", "ytd_prior_year", "qtd", "mtd",
             "prior_quarter", "prior_month"]
    for slice_fields in ((), ("region",)):
        await _check(
            source, CAL[:3], kinds, "y = 2021 AND m IN (1, 2, 10)",
            lambda m: m["y"] == 2021 and m["m"] in (1, 2, 10), slice_fields=slice_fields,
        )


async def test_months_on_rows_with_several_years_chosen_by_a_filter(source):
    """Each row is a month; the filter chooses that month of two years."""
    cells = await _check(
        source, CAL[:3], ["prior_year", "ytd", "yoy_growth", "prior_quarter"],
        "y IN (2021, 2022)", lambda m: m["y"] in (2021, 2022), shown=("m",),
    )
    plain = await source.run(
        f"SELECT SUM(amount) AS prior FROM {source.schema}.sales "
        f"WHERE EXTRACT(MONTH FROM d) = 10 AND EXTRACT(YEAR FROM d) IN (2020, 2021)"
    )
    assert cells[((), (10,))]["sales_prior_year"] == plain[0]["prior"]


async def test_one_period_chosen_by_a_filter_is_every_kind(source):
    """One chosen member: every kind has the value it has on a report that
    shows the period."""
    kinds = [k for k in KINDS if k not in ("wtd", "prior_week")]
    by_filter = await _check(
        source, CAL[:3], kinds, "y = 2021 AND m = 10",
        lambda m: (m["y"], m["m"]) == (2021, 10), slice_fields=("region",),
    )
    shown = await _report(
        source, ", ".join(["region", "y", "q", "m"] + [f"sales_{k}" for k in kinds]),
        "GROUP BY region, y, q, m",
    )
    for row in shown:
        if (row["y"], row["m"]) == (2021, 10):
            for kind in kinds:
                assert close(by_filter[((row["region"],), ())][f"sales_{kind}"], row[f"sales_{kind}"]), kind


async def test_a_row_with_no_rows_in_the_chosen_period_still_gets_its_counterpart(source):
    """US has no row in November 2021 and has one in November 2020."""
    cells = await _check(
        source, CAL[:3], ["prior_year"], "y = 2021 AND m = 11",
        lambda m: (m["y"], m["m"]) == (2021, 11), slice_fields=("region",),
    )
    plain = await source.run(
        f"SELECT SUM(amount) AS prior FROM {source.schema}.sales "
        f"WHERE region = 'US' AND d >= '2020-11-01' AND d < '2020-12-01'"
    )
    assert cells[(("US",), ())]["sales"] is None
    assert cells[(("US",), ())]["sales_prior_year"] == plain[0]["prior"] > 0


async def test_a_date_range_as_the_only_period(source):
    """A Timeline: a range of the date itself, nothing shown. The measures
    follow the default hierarchy, whose day is the full date: to-date and
    neighbour kinds have values, a full date has no counterpart."""
    low, high = Date(2021, 10, 1), Date(2022, 2, 28)
    path = CAL + [("d", None)]
    cells = await _check(
        source, path, ["ytd", "qtd", "mtd", "lag", "trailing_n", "prior_year"],
        "d >= '2021-10-01' AND d <= '2022-02-28'", lambda m: low <= m["d"] <= high,
    )
    plain = await source.run(
        f"SELECT SUM(amount) FILTER (WHERE d BETWEEN '2021-10-01' AND '2022-02-28') AS own, "
        f"SUM(amount) FILTER (WHERE d BETWEEN '2022-01-01' AND '2022-02-28') AS ytd, "
        f"SUM(amount) FILTER (WHERE d BETWEEN '2022-02-01' AND '2022-02-28') AS mtd "
        f"FROM {source.schema}.sales"
    )
    row = cells[((), ())]
    assert (row["sales"], row["sales_ytd"], row["sales_mtd"]) == (
        plain[0]["own"], plain[0]["ytd"], plain[0]["mtd"],
    )
    assert row["sales_prior_year"] is None


async def test_a_date_range_on_a_calendar_whose_day_is_a_day_of_the_month(source):
    """The same range for measures declared on the fiscal calendar table: each
    date's counterpart is the same day of the same period one fiscal year
    earlier; 21 October 2021 has none."""
    low, high = Date(2021, 10, 1), Date(2022, 2, 28)
    path = FISCAL + [("d", None)]
    cells = await _check(
        source, path, ["prior_year", "ytd", "ytd_prior_year", "lag"],
        "d >= '2021-10-01' AND d <= '2022-02-28'", lambda m: low <= m["d"] <= high,
        prefix="fiscal_sales", slice_fields=("region",),
    )
    plain = await source.run(
        f"SELECT region, SUM(amount) AS prior FROM {source.schema}.sales WHERE d IN "
        f"('2020-10-05', '2020-11-11', '2020-12-28', '2021-01-05', '2021-02-28') GROUP BY region"
    )
    assert {r["region"]: r["prior"] for r in plain} == {
        region[0]: row["fiscal_sales_prior_year"] for (region, _), row in cells.items()
    }


async def test_an_average_is_the_average_of_all_rows_of_the_set(source):
    await _check(
        source, CAL[:3], ["prior_year", "ytd", "ytd_prior_year"], "y = 2021 AND m IN (1, 2, 10)",
        lambda m: m["y"] == 2021 and m["m"] in (1, 2, 10),
        prefix="avg_sales", base="avg_sales", value=_average, slice_fields=("region",),
    )


async def test_an_unbroken_run_of_months_moves_and_extends(source):
    """January to March 2021 are neighbours (no member is missing between
    them): the previous members are December 2020 to February 2021, and a
    trailing sum of three starts two members before January."""
    await _check(
        source, CAL[:3], ["lag", "lead", "pct_change", "trailing_n", "last_n_periods"],
        "y = 2021 AND m IN (1, 2, 3)", lambda m: m["y"] == 2021 and m["m"] in (1, 2, 3),
    )


async def _settled(source, select, tail):
    sql = await compile_source_sql(f"SELECT {select} FROM shop {tail}", source.schema)
    rows = await source.run(sql)
    return settle_period_members(rows, list(rows[0].keys()))


@pytest.mark.parametrize("measure, where", [
    ("sales_lag", "y = 2021 AND m IN (1, 3)"),            # a broken run
    ("sales_trailing_n", "y = 2021 AND m IN (1, 10)"),
    ("sales_moving_avg_n", "y = 2021 AND m IN (1, 2)"),   # an average of periods' values
    ("customers_prior_year", "y IN (2021, 2022)"),        # a distinct count is not rebuilt from cells
])
async def test_an_undefined_selection_preserves_the_other_measures(source, measure, where):
    rows = await _report(source, f"region, sales, {measure}", f"WHERE {where} GROUP BY region LIMIT 1")
    assert rows[0][measure] is None and rows[0]["sales"] > 0
    assert unproven_counterpart_note(rows, list(rows[0]))


async def test_a_distinct_count_needs_one_chosen_period(source):
    rows, _ = await _settled(
        source, "region, customers, sales_prior_year",
        "WHERE y IN (2021, 2022) GROUP BY region",
    )
    assert rows and all(r["customers"] is None and r["sales_prior_year"] > 0 for r in rows)
    rows, columns = await _settled(
        source, "region, customers, customers_prior_year",
        "WHERE y = 2022 GROUP BY region",
    )
    assert columns == ["region", "customers", "customers_prior_year"]
    for row in rows:
        of = lambda year: _customers([  # noqa: E731
            r for r in source.rows if r["y"] == year and r["region"] == row["region"]
        ])
        assert (row["customers"], row["customers_prior_year"]) == (of(2022), of(2021))


async def test_a_chosen_month_without_its_year_is_several_members(source):
    rows, columns = await _settled(source, "SUM(sales_lag) AS v", "WHERE m IN (1, 2)")
    assert columns == ["v"] and rows == [{"v": None}]


async def test_a_filtered_sparse_month_uses_only_its_calendar_window(source):
    await _check(source, CAL[:3], ["trailing_n", "last_n_periods", "moving_avg_n"],
                 "y = 2021 AND m = 5", lambda m: m["y"] == 2021 and m["m"] == 5,
                 slice_fields=("region",))


@pytest.mark.parametrize("tail", [
    "WHERE y IN (2021, 2022)",
    "WHERE y IN (2021, 2022) GROUP BY region",
    "WHERE d >= '2021-01-01' AND d <= '2021-12-31'",
])
async def test_several_periods_are_not_refused(source, tail):
    """The earlier refusals of this shape are gone."""
    fields = "region, " if "region" in tail else ""
    wrap = "{}" if fields else "SUM({}) AS v"
    sql = await compile_source_sql(
        f"SELECT {fields}{wrap.format('sales_prior_year')} FROM shop {tail}", source.schema,
    )
    assert "tess_selected" in sql
