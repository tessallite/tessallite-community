"""Exercise the build statement and its generation-bound evidence together."""
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import sqlglot

from shared.semantic.build_join_keys import BuildJoinKeys, build_key_checks, columns_needing_rule, measured_pairs
from shared.semantic.materialization_plan import _CAPABILITIES, translate_canonical
from shared.source_snapshot import SourceMoment


_MISSING = object()


def _checks(*, reverse=False, date=False, collations=None, source=None):
    tables = {name: SimpleNamespace(physical_name=name) for name in ("sales", "region")}
    left, right = ("region", "sales") if reverse else ("sales", "region")
    shape = SimpleNamespace(
        columns_by_id={
            name: dict(model_table_id=name, column_name="code", is_primary_key=name == "region",
                       data_type=kind if date else "integer")
            for name, kind in (("sales", "date"), ("region", "timestamp"))
        },
        join_rows=[dict(id="edge", left_table_id=left, right_table_id=right,
                        left_column_id=left, right_column_id=right, join_type="right" if reverse else "left")],
    )
    if collations:
        for name, collation in collations.items():
            shape.columns_by_id[name]["data_type"] = "text"
            shape.columns_by_id[name]["source_collation"] = collation
    rules = {}
    if source is not None:
        rules = {name: source.get(name) for name in columns_needing_rule(shape, tables, ["edge"])}
    return BuildJoinKeys(build_key_checks(shape, tables, ["edge"], rules))


def _source(values):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("CREATE TABLE sales(code, amount); INSERT INTO sales VALUES (1, 20), (2, 50);"
                     "CREATE TABLE region(code);")
    db.executemany("INSERT INTO region VALUES (?)", [(value,) for value in values])
    return db


@pytest.mark.asyncio
@pytest.mark.parametrize("values,total,eligible", [([1, 2], 70, True), ([1, 1], 90, False), ([1, None], 70, False)])
async def test_stored_measurement_follows_build_rows_after_source_changes(monkeypatch, values, total, eligible):
    db = _source(values)
    keys = _checks()
    sql = keys.select("SELECT SUM(amount) AS total FROM sales LEFT JOIN region USING (code)")
    db.execute("CREATE TABLE stored AS " + sql)
    db.executescript("DELETE FROM region; INSERT INTO region VALUES (1), (2);")
    if eligible:
        db.execute("INSERT INTO region VALUES (2)")

    async def fetch_one(query):
        return dict(db.execute(query).fetchone())

    @asynccontextmanager
    async def checkout(*args, **kwargs):
        yield SimpleNamespace(fetch_one=fetch_one)

    monkeypatch.setattr("shared.source_executor.open_source_connection", checkout)
    await keys.read_ctas(None, "stored", "postgresql", None)
    binding = keys.stamp({}, "generation")
    assert db.execute("SELECT total FROM stored").fetchone()[0] == total
    assert bool(measured_pairs(binding, "generation")) is eligible
    assert not measured_pairs(binding, "another")
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("date", [False, True])
async def test_streamed_rows_exclude_probes_and_use_the_join_comparison(date):
    db = _source(["2026-01-01 12:01", "2026-01-01 12:02"] if date else [1, 2])
    keys = _checks(reverse=True, date=date)
    cursor = db.execute(keys.select("SELECT amount FROM sales"))
    types = {column[0]: "integer" for column in cursor.description}

    async def stream():
        for row in cursor:
            yield [dict(row)]

    assert [batch async for batch in keys.batches(stream(), types)] == [[{"amount": 20}], [{"amount": 50}]]
    assert types == {"amount": "integer"}
    binding = keys.stamp({}, "run")
    assert measured_pairs(binding, "run") == (set() if date else {("region", "sales")})
    db.close()


@pytest.mark.parametrize("connector", sorted(_CAPABILITIES))
def test_key_checks_render_in_the_source_dialect(connector):
    sql = _checks(date=True).select("SELECT amount FROM sales")
    rendered = translate_canonical(sql, connector)
    tree = sqlglot.parse_one(rendered, read=_CAPABILITIES[connector].sqlglot_dialect)
    assert {t.name for t in tree.find_all(sqlglot.exp.Table)} == {"region", "sales"}

@pytest.mark.parametrize("sales,region,join,total,certified", [
    ("nocase", "binary", "sales.code COLLATE NOCASE = region.code", 90, False),
    ("__unknown__", "__unknown__", "sales.code COLLATE NOCASE = region.code", 90, False),
    (None, None, "sales.code COLLATE NOCASE = region.code", 90, False),
    (_MISSING, _MISSING, "sales.code COLLATE NOCASE = region.code", 90, False),
    ("__database_default__", "__database_default__", "sales.code = region.code", 80, True),
])
def test_a_text_key_certifies_the_join_only_under_a_known_shared_collation(sales, region, join, total, certified):
    """An unknown or differing collation reported by the source is no proof that grouping matches the join (Bug-15295)."""
    db = _source(["a", "A"])
    db.execute("INSERT INTO sales VALUES ('a', 10)")
    keys = _checks(collations=dict.fromkeys(("sales", "region")),
                   source={} if sales is _MISSING else {"sales": sales, "region": region})
    rows = db.execute(keys.select(f"SELECT SUM(amount) AS total FROM sales LEFT JOIN region ON {join}")).fetchone()
    assert rows["total"] == total
    keys.consume(dict(rows))
    assert measured_pairs(keys.stamp({}, "run"), "run") == ({("region", "sales")} if certified else set())
    db.close()


_DEFAULT, _UNKNOWN = "__database_default__", "__unknown__"


@pytest.mark.parametrize("recorded,source,certified", [
    ((_UNKNOWN, _UNKNOWN), {"sales": _DEFAULT, "region": _DEFAULT}, True),
    ((_DEFAULT, None), {"region": _DEFAULT}, False),
    ((_DEFAULT, _DEFAULT), {}, False),
    ((_DEFAULT, _DEFAULT), {"sales": "nocase", "region": _DEFAULT}, False),
    ((_UNKNOWN, _UNKNOWN), {"sales": _DEFAULT, "region": "nocase"}, False),
    ((_UNKNOWN, _UNKNOWN), {"sales": "nocase", "region": "nocase"}, False),
    ((_UNKNOWN, _UNKNOWN), {"sales": _DEFAULT}, False),
    (("nocase", _UNKNOWN), {"sales": _DEFAULT, "region": _DEFAULT}, True),
])
def test_only_the_rule_the_source_reports_to_the_build_decides(recorded, source, certified):
    """A recorded rule may describe a database the source no longer points to (Bug-19688)."""
    keys = _checks(collations=dict(zip(("sales", "region"), recorded)), source=source)
    assert bool(keys.checks) is certified


@pytest.mark.parametrize("connector", sorted(_CAPABILITIES))
def test_keys_of_a_pinned_build_are_measured_at_the_pinned_moment(connector):
    """The key proof belongs to the stored rows, so it reads the same moment or is not made."""
    keys = _checks()
    moment = datetime(2026, 12, 1, 8, 30, tzinfo=timezone.utc)
    keys.read_as_of = SourceMoment(moment)
    if _CAPABILITIES[connector].historical_read_at_commit:
        # Bug-19699: each table is read at its own last commit.
        keys.read_as_of = SourceMoment(moment.replace(year=2027), {("region",): moment})
    # The check of a join the statement leaves out is a constant: it reads no
    # table, so it holds at every moment (Bug-13361).
    keys.checks.append({"key": "calendar", "peer": "sales", "sql": "SELECT 1"})
    sql = keys.select("SELECT 1 AS total", connector)
    if _CAPABILITIES[connector].historical_read_clause:
        assert "2026-12-01 08:30:00+00:00" in sql
        assert set(keys._names.values()) == {("region", "sales"), ("calendar", "sales")}
    else:
        assert sql == "SELECT 1 AS total"
        assert keys.stamp({}, "run")["unique_join_keys"] == []
