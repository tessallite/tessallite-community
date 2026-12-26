"""Bug-8285 rewriter-level guard: the projected caption column must reach BOTH
the emitted SELECT and the emitted GROUP BY.

The boundary test in ``test_bug8285_caption_augmentation.py`` proves the
augmentation appends the synthetic dim / passthrough / grain entry. That is
necessary but NOT sufficient: a display column that lands in SELECT but not
GROUP BY is an ungrouped, non-aggregated column under a GROUP BY — a hard
source-DB error (PostgreSQL 42803), which turns a working pivot into a SOAP
fault. This test drives the augmentation output through the REAL source rewriter
(``_build_source_sql``) OFFLINE (deterministic FakeDB, no live stack) and asserts
the emitted SQL structurally: display column in SELECT AS ``<dim>__caption`` AND
in GROUP BY. Reverting the grain append (or the SELECT passthrough) fails this.
"""
from __future__ import annotations

import types

import pytest
from result_fakes import ScalarResult

from conftest import attach_fixture_deployed_shape
import sqlglot
from sqlglot import exp

from src.api.routes import _augment_execute_with_caption_columns
from src.ir.logical_query import BoundQuery
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.query_rewriter import _build_source_sql
from test_binder_hidden_select import _bind_hidden_hierarchy, hidden_hierarchy_db

from shared.db.models import (
    DataSource,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)
from label_ids import label_id


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return ScalarResult(self._rows)

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class FakeDB:
    def __init__(self, *, tables, columns, measures, udas=()):
        self.tables = list(tables)
        self.columns = list(columns)
        self.measures = list(measures)
        self.udas = list(udas)
        self._cols_by_id = {c.id: c for c in columns}

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        if entity is ModelTable:
            return _Result(self.tables)
        if entity is ModelColumn:
            return _Result(self.columns)
        if entity is Join:
            return _Result([])
        if entity is UserDefinedAttribute:
            return _Result(self.udas)
        if entity is Measure:
            return _Result(self.measures)
        if entity is DataSource:
            return _Result([])
        raise AssertionError(f"Unexpected entity: {entity!r}")

    async def get(self, model_cls, pk):
        # The caption augmentation loads the DISPLAY ModelColumn by id.
        if model_cls is ModelColumn:
            return self._cols_by_id.get(pk)
        return None


def _tbl():
    return types.SimpleNamespace(
        id=label_id("t-fact"), model_id=label_id("m1"), physical_name="demo.tx", alias="tx",
        table_type="fact", source_id=label_id("s1"),
    )


def _col(id_, name):
    return types.SimpleNamespace(id=id_, model_table_id=label_id("t-fact"), column_name=name)


def _meas(id_, name, source_column_id):
    return types.SimpleNamespace(
        id=id_, model_id=label_id("m1"), name=name, display_name=name,
        measure_type="standard", default_agg="sum", is_additive=True,
        source_column_id=source_column_id, user_defined_attribute_id=None,
        expression=None, calc_agg_mode=None, variant_kind=None,
        variant_of_measure_id=None, variant_n=None, is_invalid=False,
        invalid_reason=None, semi_additive_behavior=None,
    )


def _dim(id_, name, source_column_id, display_column_id=None):
    return types.SimpleNamespace(
        id=id_, model_id=label_id("m1"), name=name, display_name=name,
        source_column_id=source_column_id, user_defined_attribute_id=None,
        display_column_id=display_column_id,
    )


def _db():
    cols = [
        _col(label_id("c-pcode"), "product_code"),
        _col(label_id("c-pname"), "product_name"),
        _col(label_id("c-amount"), "amount"),
    ]
    return FakeDB(
        tables=[_tbl()],
        columns=cols,
        measures=[_meas(label_id("m-amount"), "amount", label_id("c-amount"))],
    )


def _bound(raw_sql, *, dims, measures):
    lq = parse_sql_to_ir(raw_sql, str(label_id("m1")))
    model = types.SimpleNamespace(
        id=label_id("m1"), slug="modely", display_name="modely", deployed_version_id="v1",
    )
    return BoundQuery(
        logical_query=lq,
        model=model,
        resolved_measures=measures,
        resolved_dimensions=dims,
        resolved_filters=[],
    )


def _group_by_columns(sql: str) -> set[str]:
    ast = sqlglot.parse_one(sql, read="postgres")
    select = ast if isinstance(ast, exp.Select) else ast.find(exp.Select)
    group = select.args.get("group")
    if group is None:
        return set()
    return {c.name.lower() for c in group.find_all(exp.Column)}


def _product_hierarchy():
    return {
        "id": label_id("h-product"), "name": "Product",
        "levels": [{
            "id": label_id("l-code"), "name": "Code", "ordinal": 0,
            "key_attribute_id": label_id("c-pcode"), "key_attribute_source": "physical_column",
            "attributes": [{
                "attribute_id": label_id("c-pname"), "attribute_source": "physical_column",
                "role": "display",
            }],
        }],
    }


@pytest.mark.asyncio
async def test_caption_reaches_select_and_group_by():
    pcode = _dim(label_id("d-pcode"), "product_code", label_id("c-pcode"))
    amount = _meas(label_id("m-amount"), "amount", label_id("c-amount"))
    bq = _bound(
        'SELECT product_code, SUM(amount) FROM tx GROUP BY product_code',
        dims=[pcode], measures=[amount],
    )
    assert bq.logical_query.grain == ["product_code"]

    # Bug-10627: the caption is the display attribute of the hierarchy level
    # product_code keys (deployed snapshot), not a flat display column.
    await attach_fixture_deployed_shape(bq, _db())
    bq.deployed_shape.hierarchy_rows = [_product_hierarchy()]
    added = await _augment_execute_with_caption_columns(
        bq, _db(), ["product_code"]
    )
    assert added == ["product_code__caption"]
    # grain now carries the caption alias (so it enters GROUP BY).
    assert "product_code__caption" in bq.logical_query.grain

    sql = await _build_source_sql(bq, _db(), target_dialect="postgres")

    # The declared companion is projected, including its bound key fallback.
    ast = sqlglot.parse_one(sql, read="postgres")
    caption = next(item for item in ast.expressions if item.alias == "product_code__caption")
    assert {c.name for c in caption.find_all(exp.Column)} == {"product_name", "product_code"}
    # GROUP BY includes the display column (else the query faults at the source).
    gb = _group_by_columns(sql)
    assert "product_name" in gb, (
        f"display column missing from GROUP BY (would fault at source, "
        f"PostgreSQL 42803): {sql}"
    )
    assert "product_code" in gb, f"key column dropped from GROUP BY: {sql}"
    # The measure is still aggregated.
    assert "SUM(" in sql.upper(), f"measure aggregate missing: {sql}"


@pytest.mark.asyncio
@pytest.mark.parametrize("captions", [(None, "K"), (None, "\t"), (None, "\r\n"),
                                     (None, "\u00a0"), (None, "\u2003"), ("", "K")])
@pytest.mark.parametrize("aggregation,expected", [("sum", 30), ("avg", 15), ("count_distinct", 2)])
async def test_effective_captions_group_before_source_aggregation(captions, aggregation, expected):
    import sqlite3

    pcode = _dim(label_id("d-pcode"), "product_code", label_id("c-pcode"))
    amount = _meas(label_id("m-amount"), "amount", label_id("c-amount"))
    expression = "COUNT(DISTINCT amount)" if aggregation == "count_distinct" else f"{aggregation}(amount)"
    bq = _bound(f'SELECT product_code, {expression} AS amount FROM tx GROUP BY product_code',
                dims=[pcode], measures=[amount])
    db = _db()
    await attach_fixture_deployed_shape(bq, db)
    bq.deployed_shape.hierarchy_rows = [_product_hierarchy()]
    await _augment_execute_with_caption_columns(bq, db, ["product_code"])
    sql = await _build_source_sql(bq, db, target_dialect="postgres")
    # Execute the actual projection/grouping emitted by the source rewriter.
    with sqlite3.connect(":memory:") as source:
        source.execute("ATTACH DATABASE ':memory:' AS demo")
        source.execute("CREATE TABLE demo.tx (product_code TEXT, product_name TEXT, amount REAL)")
        source.executemany("INSERT INTO demo.tx VALUES (?, ?, ?)",
                           [("K", captions[0], 10), ("K", captions[1], 20)])
        cursor = source.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
        rows = [dict(zip([c[0] for c in cursor.description], row)) for row in cursor]
    assert rows == [{"product_code": "K", "amount": expected, "product_code__caption": "K"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [True, False])
@pytest.mark.parametrize("missing", [None, "", "\t\r\n", "\u00a0\u2003"])
@pytest.mark.parametrize("aggregation,expected", [("sum", 30), ("avg", 15), ("count_distinct", 2)])
@pytest.mark.parametrize("key_source", ["physical_column", "user_defined_attribute"])
@pytest.mark.parametrize("declaration", ["boolean", "bit"])
async def test_boolean_key_caption_fallback_groups_with_its_authored_spelling(key, missing, aggregation, expected, key_source, declaration):
    """Bug-12022: typed fallback groups before SUM/AVG/distinct count."""
    import sqlite3

    pcode = _dim(label_id("d-pcode"), "product_code", label_id("c-pcode"))
    amount = _meas(label_id("m-amount"), "amount", label_id("c-amount"))
    expression = "COUNT(DISTINCT amount)" if aggregation == "count_distinct" else f"{aggregation}(amount)"
    bound = _bound(f'SELECT product_code, {expression} AS amount FROM tx GROUP BY product_code',
                   dims=[pcode], measures=[amount])
    db = _db()
    db.columns[0].data_type = declaration
    db.columns[1].data_type = "text"
    hierarchy = _product_hierarchy()
    if key_source == "user_defined_attribute":
        db.udas = [types.SimpleNamespace(
            id=label_id("u-bool"), model_id=label_id("m1"), table_id=label_id("t-fact"), name="bool_key",
            expression='demo.tx.product_code', output_data_type=declaration, is_invalid=False,
        )]
        pcode.source_column_id = None
        pcode.user_defined_attribute_id = label_id("u-bool")
        hierarchy["levels"][0].update(key_attribute_id=label_id("u-bool"), key_attribute_source=key_source)
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.hierarchy_rows = [hierarchy]
    await _augment_execute_with_caption_columns(bound, db, ["product_code"])
    sql = await _build_source_sql(bound, db, target_dialect="postgres")
    with sqlite3.connect(":memory:") as source:
        source.execute("ATTACH DATABASE ':memory:' AS demo")
        source.execute("CREATE TABLE demo.tx (product_code BOOLEAN, product_name TEXT, amount REAL)")
        source.executemany("INSERT INTO demo.tx VALUES (?, ?, ?)", [(key, missing, 10), (key, str(key), 20)])
        cursor = source.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
        rows = [dict(zip([column[0] for column in cursor.description], row)) for row in cursor]
    assert rows == [{"product_code": key, "amount": expected, "product_code__caption": str(key)}]


@pytest.mark.asyncio
async def test_no_caption_signal_leaves_sql_unchanged():
    pcode = _dim(label_id("d-pcode"), "product_code", label_id("c-pcode"), display_column_id=label_id("c-pname"))
    amount = _meas(label_id("m-amount"), "amount", label_id("c-amount"))
    bq = _bound(
        'SELECT product_code, SUM(amount) FROM tx GROUP BY product_code',
        dims=[pcode], measures=[amount],
    )
    # No signal -> no augmentation -> no caption column.
    added = await _augment_execute_with_caption_columns(bq, _db(), None)
    assert added == []
    await attach_fixture_deployed_shape(bq, _db())
    sql = await _build_source_sql(bq, _db(), target_dialect="postgres")
    assert "__caption" not in sql, f"caption column leaked without a signal: {sql}"


@pytest.mark.asyncio
@pytest.mark.parametrize("declaration", ["bit varying(8)", "varbit(8)", "bit(8)", "bit(1)"])
@pytest.mark.parametrize("role", ["key", "display"])
@pytest.mark.parametrize("source_kind", ["physical_column", "user_defined_attribute"])
async def test_bit_string_hierarchy_captions_preserve_their_text(declaration, role, source_kind):
    """Bug-12123: the complete declaration governs both caption SQL operands."""
    import sqlite3

    key = _dim(label_id("d-pcode"), "product_code", label_id("c-pcode"))
    amount = _meas(label_id("m-amount"), "amount", label_id("c-amount"))
    bound = _bound('SELECT product_code, SUM(amount) AS amount FROM tx GROUP BY product_code',
                   dims=[key], measures=[amount])
    db = _db()
    db.columns[0].data_type = declaration if role == "key" else "text"
    db.columns[1].data_type = declaration if role == "display" else "text"
    hierarchy = _product_hierarchy()
    if source_kind == "user_defined_attribute":
        db.udas = [types.SimpleNamespace(
            id=label_id("u-bits"), model_id=label_id("m1"), table_id=label_id("t-fact"), name="bit_value",
            expression='demo.tx.product_code', output_data_type=db.columns[0].data_type, is_invalid=False,
        )]
        key.source_column_id, key.user_defined_attribute_id = None, label_id("u-bits")
        hierarchy["levels"][0].update(key_attribute_id=label_id("u-bits"), key_attribute_source=source_kind)
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.hierarchy_rows = [hierarchy]
    await _augment_execute_with_caption_columns(bound, db, ["product_code"])
    sql = await _build_source_sql(bound, db, target_dialect="postgres")
    value = "1" if declaration == "bit(1)" else "01010011"
    with sqlite3.connect(":memory:") as source:
        source.execute("ATTACH DATABASE ':memory:' AS demo")
        source.execute("CREATE TABLE demo.tx (product_code TEXT, product_name TEXT, amount REAL)")
        source.executemany("INSERT INTO demo.tx VALUES (?, ?, ?)",
                           [(value, None, 10), (value, value, 20)])
        cursor = source.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
        rows = [dict(zip([column[0] for column in cursor.description], row)) for row in cursor]
    assert rows == [{"product_code": value, "amount": 30, "product_code__caption": value}]


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [1, 8])
@pytest.mark.parametrize("role", ["key", "display"])
async def test_discovered_postgresql_bits_reach_governed_caption_queries(monkeypatch, width, role):
    import os
    import uuid
    from contextlib import asynccontextmanager
    import asyncpg
    from shared import source_introspection, source_pool
    from shared.source_executor import SourceConnection
    from shared.connector_qualify import quote_identifier

    dsn = os.environ.get("SYSTEM_DATABASE_URL")
    if not dsn:
        pytest.skip("SYSTEM_DATABASE_URL must name a disposable PostgreSQL fixture")
    connection = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    schema = "caption_" + uuid.uuid4().hex
    quoted = quote_identifier("postgresql", schema)
    try:
        await connection.execute(f'CREATE SCHEMA {quoted}')
        key_type = f"bit({width})" if role == "key" else "text"
        caption_type = f"bit({width})" if role == "display" else "text"
        await connection.execute(f'CREATE TABLE {quoted}.tx(product_code {key_type}, product_name {caption_type}, amount numeric)')
        value = "1" if width == 1 else "01010011"
        await connection.execute(f"INSERT INTO {quoted}.tx VALUES ('{value}', NULL, 10), ('{value}', '{value}', 20)")

        @asynccontextmanager
        async def acquire(*args, **kwargs):
            yield connection

        monkeypatch.setattr(source_pool, "acquire_source_connection", acquire)
        creds = {"host": "isolated-fixture", "port": 5432, "database": "fixture"}
        tenant = types.SimpleNamespace(info={"tenant_id": str(uuid.uuid4())})
        discovered = await source_introspection._discover_columns_pg(creds, {}, schema=schema, table="tx", tenant_session=tenant)
        profiled, count = await source_introspection._profile_pg(creds, {}, schema=schema, table="tx", tenant_session=tenant)
        assert count == 2
        declarations = {column["column_name"]: column["data_type"] for column in discovered}
        assert declarations == {column["column_name"]: column["data_type"] for column in profiled}
        assert declarations["product_code" if role == "key" else "product_name"] == f"bit({width})"

        key = _dim(label_id("d-pcode"), "product_code", label_id("c-pcode"))
        bound = _bound('SELECT product_code, SUM(amount) AS amount FROM modely GROUP BY product_code',
                       dims=[key], measures=[_meas(label_id("m-amount"), "amount", label_id("c-amount"))])
        db = _db()
        db.tables[0].physical_name = schema + ".tx"
        for column in db.columns:
            column.data_type = declarations[column.column_name]
        await attach_fixture_deployed_shape(bound, db)
        bound.deployed_shape.hierarchy_rows = [_product_hierarchy()]
        await _augment_execute_with_caption_columns(bound, db, ["product_code"])
        sql = await _build_source_sql(bound, db, target_dialect="postgres")
        rows = await SourceConnection(connection, "postgresql").fetch(sql)
        assert len(rows) == 1
        returned_key = rows[0]["product_code"]
        assert returned_key == (asyncpg.BitString(value) if role == "key" else value)
        assert rows[0]["product_code__caption"] == value
        assert rows[0]["amount"] == 30
    finally:
        await connection.execute(f'DROP SCHEMA IF EXISTS {quoted} CASCADE')
        await connection.close()


@pytest.mark.asyncio
async def test_flat_display_column_groups_by_the_key_only_bug10627():
    """Owner decision 2026-10-01: a flat dimension's display column never pairs
    a caption, so the pivot groups by the key alone (Bug-10621's split slices)."""
    pcode = _dim(label_id("d-pcode"), "product_code", label_id("c-pcode"), display_column_id=label_id("c-pname"))
    amount = _meas(label_id("m-amount"), "amount", label_id("c-amount"))
    bq = _bound(
        'SELECT product_code, SUM(amount) FROM tx GROUP BY product_code',
        dims=[pcode], measures=[amount],
    )
    await attach_fixture_deployed_shape(bq, _db())
    added = await _augment_execute_with_caption_columns(bq, _db(), ["product_code"])
    assert added == []
    sql = await _build_source_sql(bq, _db(), target_dialect="postgres")
    assert "__caption" not in sql
    assert _group_by_columns(sql) == {"product_code"}, sql


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("caption_policy", ["allowed", "excluded_dimension", "cls_restricted"])
async def test_member_domain_caption_request_binds_and_renders_declared_display(
    hidden_hierarchy_db, grouped, caption_policy,
):
    """Bug-11008 / Bug-11448: full-domain context uses the existing grouped caption owner,
    and projects the declared display column only when permitted by the persona surface.

    Test escape: gateway network fixtures captioned an ungrouped request, and
    _display_column_is_bound checked deployment binding without persona/CLS rules.
    Guard: actual snapshot/parse/persona bind/augmentation/source rendering;
    ungrouped or unauthorized has no companion, grouped + authorized retains parent/key/display. Tier: T3.
    """
    from uuid import UUID
    from src.api.routes import (
        _DISCOVER_DISPLAY_ALIAS,
        _augment_discover_with_display_column,
        _execute_caption_columns,
    )

    db = hidden_hierarchy_db
    caption_col_id = db.snapshot["columns"][3]["id"]
    db.snapshot["hierarchies"][0]["levels"][1]["attributes"] = [{
        "attribute_id": caption_col_id,
        "attribute_source": "physical_column", "role": "display",
    }]
    persona = db.persona("dimensions")
    if caption_policy == "allowed":
        persona.included_dimension_ids = [d["id"] for d in db.snapshot["dimensions"]]
    elif caption_policy == "cls_restricted":
        persona.included_dimension_ids = [d["id"] for d in db.snapshot["dimensions"]]
        db.cls_deny = True
        db.leaf_id = UUID(caption_col_id)

    expect_caption = grouped and caption_policy == "allowed"
    keys = "product_root, domain_product_key"
    request = (f"SELECT {keys} FROM hidden_hierarchy GROUP BY {keys} "
               if grouped else f"SELECT DISTINCT {keys} FROM hidden_hierarchy ")
    request += f"ORDER BY {keys} LIMIT 41"
    bound = await _bind_hidden_hierarchy(db, request, persona)
    added = await _augment_execute_with_caption_columns(
        bound, db, ["domain_product_key"], persona=persona,
    )
    assert added == (["domain_product_key__caption"] if expect_caption else [])
    sql = await _build_source_sql(bound, db, target_dialect="postgres")
    select = sqlglot.parse_one(sql, read="postgres")
    outputs = {item.alias_or_name: item for item in select.expressions}
    assert {"product_root", "domain_product_key"}.issubset(outputs)
    assert bound.logical_query.limit == 41
    assert [item[0] for item in bound.logical_query.order_by] == ["product_root", "domain_product_key"]
    assert _execute_caption_columns(bound, list(outputs)) == (
        {"domain_product_key": "domain_product_key__caption"} if expect_caption else None
    )
    if expect_caption:
        caption = outputs["domain_product_key__caption"]
        assert {c.name for c in caption.find_all(exp.Column)} == {"caption", "product_key"}
        assert _group_by_columns(sql) == {"product_key", "caption"}
        assert str(bound.resolved_dimensions[-1].source_column_id) == caption_col_id
    else:
        assert "domain_product_key__caption" not in outputs
        assert _group_by_columns(sql) == ({"product_key"} if grouped else set())

    discover_bound = await _bind_hidden_hierarchy(
        db, "SELECT DISTINCT domain_product_key FROM hidden_hierarchy", persona,
    )
    discover_alias = await _augment_discover_with_display_column(
        discover_bound, db, persona=persona,
    )
    assert discover_alias == (
        _DISCOVER_DISPLAY_ALIAS if caption_policy == "allowed" else None
    )
