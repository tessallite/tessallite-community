"""The source rows and the rule, for the period known-answer tests.

``source`` creates the fixture model's tables in a PostgreSQL schema and reads
them back the way a plain reader of the source sees them. ``Oracle`` applies
the rule (a period is a member of a hierarchy level; order by first date;
position inside the parent) to those rows. Neither looks at the product's SQL.
"""
from __future__ import annotations

import os
import types
import uuid
from datetime import date as Date
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from period_members_fixture import ROWS, SCHEMA_SQL, fiscal_row, retail_row

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
FLAG = "_period_members__"

# What a plain reader of the source sees: every fact row with the level values
# its date has in each hierarchy.
SOURCE_ROWS = """
SELECT s.d, s.region, s.amount, s.cust,
       EXTRACT(YEAR FROM s.d)::int AS y, EXTRACT(QUARTER FROM s.d)::int AS q,
       EXTRACT(MONTH FROM s.d)::int AS m, s.d AS day,
       (EXTRACT(YEAR FROM s.d) * 100 + EXTRACT(MONTH FROM s.d))::int AS ym,
       f.fyear, f.fquarter, f.fperiod, f.fday, r.ryear, r.rperiod, r.rweek
FROM {s}.sales s
LEFT JOIN {s}.fcal f ON f.date_key = s.d
LEFT JOIN {s}.rcal r ON r.date_key = s.d
"""

UNIT = {
    "prior_year": "year", "same_period_last_year": "year", "yoy_growth": "year",
    "yoy_growth_pct": "year", "cagr": "year", "ytd": "year", "period_to_date": "year",
    "ytd_prior_year": "year", "prior_quarter": "quarter", "qtd": "quarter",
    "prior_month": "month", "mtd": "month", "prior_week": "week", "wtd": "week",
}
# hierarchy path (field, declared unit), top level first
CAL = [("y", "year"), ("q", "quarter"), ("m", "month"), ("day", "day")]
FISCAL = [("fyear", "year"), ("fquarter", "quarter"), ("fperiod", "month"), ("fday", "day")]
RETAIL = [("ryear", "year"), ("rperiod", "month"), ("rweek", "week")]


@pytest.fixture
async def source():
    if not _DB_URL:
        pytest.skip("TESSALLITE_VERSIONING_DB_URL is not set")
    engine = create_async_engine(_DB_URL)
    schema = f"period_{uuid.uuid4().hex[:10]}"
    days = sorted({Date.fromisoformat(row[0]) for row in ROWS})
    async with engine.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
        for statement in SCHEMA_SQL.format(s=schema).split(";"):
            if statement.strip():
                await conn.execute(text(statement))
        for d, region, amount, cust in ROWS:
            await conn.execute(
                text(f"INSERT INTO {schema}.sales VALUES (:d, :r, :a, :c)"),
                {"d": Date.fromisoformat(d), "r": region, "a": amount, "c": cust},
            )
        for day in days:
            f, r = fiscal_row(day), retail_row(day)
            await conn.execute(text(
                f"INSERT INTO {schema}.fcal VALUES (:k, {f[1]}, {f[2]}, {f[3]}, {f[4]})"
            ), {"k": day})
            await conn.execute(text(
                f"INSERT INTO {schema}.rcal VALUES (:k, {r[1]}, {r[2]}, {r[3]})"
            ), {"k": day})
    async with engine.connect() as conn:
        rows = [dict(row._mapping) for row in await conn.execute(
            text(SOURCE_ROWS.format(s=schema))
        )]

    async def run(sql: str) -> list[dict]:
        async with engine.connect() as conn:
            return [dict(row._mapping) for row in await conn.execute(text(sql))]

    async def run_positional(sql: str):
        """Retain SQL's ordered columns, including repeated public labels."""
        async with engine.connect() as conn:
            result = await conn.execute(text(sql))
            return list(result.keys()), [tuple(row) for row in result]

    yield types_namespace(schema=schema, rows=rows, run=run, run_positional=run_positional)
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    await engine.dispose()


def types_namespace(**kwargs):
    return types.SimpleNamespace(**kwargs)


class Oracle:
    """The rule, applied to the source rows. Independent of the product's SQL."""

    def __init__(self, rows, path, slice_fields=()):
        self.rows, self.path, self.slice_fields = rows, [f for f, _ in path], slice_fields
        self.units = [u for _, u in path]
        first: dict = {}
        for row in rows:
            member = self.member(row)
            first[member] = min(first.get(member, row["d"]), row["d"])
        self.first = first
        self.seq = self._rank(first)

    def member(self, row):
        return tuple(row[f] for f in self.path)

    @staticmethod
    def _rank(first_by_key):
        ordered = sorted(set(first_by_key.values()))
        return {key: ordered.index(value) + 1 for key, value in first_by_key.items()}

    def _ref_seq(self, p):
        first: dict = {}
        for member, value in self.first.items():
            first[member[: p + 1]] = min(first.get(member[: p + 1], value), value)
        return self._rank(first)

    def positions(self):
        """Position of every member inside its parent, level by level: the rank
        of its value among the values of every parent of the same kind."""
        path = {member[:1]: () for member in self.first}
        for level in range(1, len(self.path)):
            first: dict = {}
            for member, value in self.first.items():
                node = member[: level + 1]
                first[node] = min(first.get(node, value), value)
            place: dict = {}   # (kind, value) -> [largest place, earliest date]
            for parent in {node[:-1] for node in first}:
                children = sorted((d, node) for node, d in first.items() if node[:-1] == parent)
                order = sorted({d for d, _ in children})
                for d, node in children:
                    key = (path[parent], node[-1])
                    seen = place.setdefault(key, [0, d])
                    seen[0], seen[1] = max(seen[0], order.index(d) + 1), min(seen[1], d)
            # The date itself below the lowest level: when no member of that
            # level holds two dates, the date is that member and has its one
            # position.
            same_member = (
                level == len(self.path) - 1 and self.units[level] is None
                and all(v[0] == 1 for v in place.values())
            )
            for kind in {key[0] for key in place}:
                ranked = sorted({tuple(v) for k, v in place.items() if k[0] == kind})
                for (k, value), v in place.items():
                    if k == kind:
                        place[(k, value)] = 1 if same_member else ranked.index(tuple(v)) + 1
            for node in first:
                path[node] = path[node[:-1]] + (place[(path[node[:-1]], node[-1])],)
        return path

    def counterpart(self, member, p, back=1, *, identity=False):
        ref_seq = self._ref_seq(p)
        path = self.positions()
        wanted = ref_seq[member[: p + 1]] - back
        # A date key names a unique day, not a recurring business identity.
        # Equal places cannot supply an identity for it.
        for level in range(p + 1, len(member)):
            if self.units[level] not in ("year", "quarter", "month", "week", None):
                parents = {}
                for key in self.first:
                    parents.setdefault(key[level], set()).add(key[:level])
                if not any(len(seen) > 1 for seen in parents.values()):
                    return None
        for other in self.first:
            def identity_path(key):
                parents = {}
                if self.units[-1] is None:
                    for m in self.first:
                        parents.setdefault(m[:-1], set()).add(m[-1])
                only_date = bool(parents) and all(len(dates) == 1 for dates in parents.values())
                return key[p + 1:-1] + (1,) if only_date else key[p + 1:]
            same = identity_path(other) == identity_path(member) if identity else path[other][p:] == path[member][p:]
            if ref_seq[other[: p + 1]] == wanted and same:
                return other
        return None

    def cells(self, value):
        """value(rows) per (slice, member), for the cells that have rows."""
        groups: dict = {}
        for row in self.rows:
            key = (tuple(row[f] for f in self.slice_fields), self.member(row))
            groups.setdefault(key, []).append(row)
        return groups, {key: value(rows) for key, rows in groups.items()}

    def slot(self, member):
        if None in member:
            return None
        date = self.first[member]
        unit = self.units[-1]
        if unit in ("day", None):
            return date.toordinal()
        if unit == "week":
            return date.toordinal() // 7
        if self.path[-1] == "ym":
            return date.year * 12 + date.month
        if unit == "year":
            return member[0]
        width = 4 if unit == "quarter" else 12
        return member[0] * width + member[-1]

    def expected(self, kind, n, value=lambda rows: sum(r["amount"] for r in rows)):
        groups, cells = self.cells(value)
        p = self.units.index(UNIT[kind]) if kind in UNIT else None
        out = {}
        for (slice_, member), own in cells.items():
            seq = self.seq[member]
            in_slice = sorted(
                (self.seq[m], m) for (s, m) in cells if s == slice_
            )

            def rows_of(members):
                return [r for m in members for r in groups.get((slice_, m), [])]

            def to_date(target):
                members = [m for _, m in in_slice
                           if m[: p + 1] == target[: p + 1] and self.seq[m] <= self.seq[target]]
                rows = rows_of(members)
                return value(rows) if rows else None

            def at(order):
                return next((cells[(slice_, m)] for s, m in in_slice if s == order), None)

            if kind in ("ytd", "qtd", "mtd", "wtd", "period_to_date"):
                result = to_date(member)
            elif kind == "ytd_prior_year":
                other = self.counterpart(member, p, identity=True)
                result = to_date(other) if other is not None else None
            elif kind in ("prior_year", "prior_quarter", "prior_month", "prior_week",
                          "same_period_last_year", "yoy_growth", "yoy_growth_pct", "cagr"):
                other = self.counterpart(member, p, n if kind == "cagr" else 1, identity=UNIT[kind] == "year")
                prior = cells.get((slice_, other)) if other is not None else None
                if kind == "yoy_growth":
                    result = None if prior is None else own - prior
                elif kind == "yoy_growth_pct":
                    result = None if not prior else (own - prior) / Decimal(prior)
                elif kind == "cagr":
                    result = (None if prior is None or prior <= 0 or own < 0
                              else Decimal(float(own / Decimal(prior)) ** (1.0 / n)) - 1)
                else:
                    result = prior
            elif kind == "lag":
                result = at(seq - 1)
            elif kind == "lead":
                result = at(seq + 1)
            elif kind == "pct_change":
                prior = at(seq - 1)
                result = None if not prior else (own - prior) / Decimal(prior)
            else:  # trailing_n, last_n_periods, moving_avg_n
                end = self.slot(member)
                values = [
                    cells[slice_, m] for _, m in in_slice
                    if end is not None and self.slot(m) is not None and end - n < self.slot(m) <= end
                    and cells[slice_, m] is not None
                ]
                if not values:
                    result = None
                elif kind == "moving_avg_n":
                    result = sum(values) / Decimal(len(values))
                else:
                    result = sum(values)
            out[(slice_, member)] = result
        return out


def close(actual, expected) -> bool:
    if actual is None or expected is None:
        return actual is None and expected is None
    actual, expected = Decimal(str(actual)), Decimal(str(expected))
    return abs(actual - expected) <= max(abs(expected), Decimal(1)) * Decimal("1e-9")
