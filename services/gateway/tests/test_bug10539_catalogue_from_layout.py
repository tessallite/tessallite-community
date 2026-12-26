"""Bug-10539 L2 — the JDBC catalogue imitation is built from the generated
PostgreSQL 15 layout, and governance is unchanged.

Spec R2: every relation with every column exists; settings answer any
``current_setting`` / ``SHOW``; populating fills known columns and does not
change which objects are listed. Spec R3: listings follow only the persona-bound
surface; the query connection stays read-only.

Execution scope: isolated (in-memory SQLite). Tier: T2.
"""
from __future__ import annotations

import sqlite3

import pytest

from src.jdbc import catalogue as catalogue_mod
from src.jdbc.catalogue import CatalogueDB, CatalogueQueryError
from src.jdbc.pg_catalogue_layout import load_layout, setting_value
from src.jdbc.server import PGWireServer

_COLUMNS = {
    "sales": [
        {"name": "order_id", "data_type": "bigint", "is_primary_key": True, "description": "Order"},
        {"name": "amount", "data_type": "numeric(18,2)", "kind": "measure"},
    ],
    "region": [{"name": "region_code", "data_type": "text", "is_primary_key": True}],
}


def _catalogue(**kwargs) -> CatalogueDB:
    return CatalogueDB(
        model_names=["sales", "region"],
        table_columns=_COLUMNS,
        table_descriptions={"sales": "Sales facts"},
        table_foreign_keys={"sales": [{
            "column_name": "order_id", "foreign_table_name": "region",
            "foreign_column_name": "region_code",
        }]},
        tenant_slug="acme",
        table_project_slug={"sales": "retail", "region": "retail"},
        **kwargs,
    )


def test_every_layout_relation_exists_with_every_column_in_postgresql_order():
    cat = _catalogue()
    conn = cat._conn_rw  # PRAGMA with an argument is refused on the query handle
    for (schema, name), relation in load_layout().relations.items():
        table = catalogue_mod._sqlite_table_name(schema, name)
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
        expected = [c.name for c in relation.columns]
        assert columns[: len(expected)] == expected, (schema, name)
        extras = columns[len(expected):]
        assert extras == [c for c, _ddl in catalogue_mod._COMPAT_EXTRA_COLUMNS.get(table, [])]
    cat.close()


def test_every_catalogue_relation_is_answered():
    cat = _catalogue()
    for (schema, name) in load_layout().relations:
        result = cat.execute(f"SELECT * FROM {schema}.{name}")
        assert result is not None, (schema, name)
    cat.close()


def test_unfilled_columns_hold_postgresql_defaults():
    cat = _catalogue()
    columns, rows = cat.execute(
        "SELECT relname, relam, relallvisible, reltoastrelid, relacl FROM pg_class "
        "WHERE relname = 'sales'"
    )
    assert rows == [["sales", "2", "0", "0", None]]
    cat.close()


def test_settings_come_from_the_layout_with_tessallite_overlays():
    cat = _catalogue()
    _cols, rows = cat.execute("SELECT count(*) FROM pg_settings")
    assert int(rows[0][0]) == len(load_layout().setting_rows)
    _cols, rows = cat.execute(
        "SELECT name, setting FROM pg_settings WHERE name IN "
        "('server_version', 'TimeZone', 'max_index_keys', 'client_encoding', 'work_mem') "
        "ORDER BY name"
    )
    assert dict(map(tuple, rows)) == {
        "server_version": load_layout().server_version,
        "TimeZone": "UTC",
        "max_index_keys": "32",
        "client_encoding": "UTF8",
        "work_mem": "4096",
    }
    _cols, rows = cat.execute("SELECT current_setting('work_mem'), current_setting('server_version_num')")
    assert rows == [["4096", load_layout().server_version_num]]
    cat.close()


@pytest.mark.parametrize("statement, label, value", [
    ("SHOW server_version", "server_version", None),
    ("SHOW work_mem", "work_mem", "4096"),
    ("SHOW timezone", "TimeZone", "UTC"),
    ("SHOW TRANSACTION ISOLATION LEVEL", "transaction_isolation", "read committed"),
    ("SHOW max_index_keys", "max_index_keys", "32"),
])
def test_show_answers_any_setting(statement, label, value):
    server = PGWireServer()
    columns, rows, err = server._handle_show_extended(statement.upper())
    assert err is None
    assert columns[0][0] == label
    assert rows == [[value if value is not None else setting_value("server_version")]]


def test_show_unknown_setting_is_the_postgresql_error():
    """Bug-10542: SHOW of an unknown name answered a blank row; PostgreSQL
    raises 42704, as current_setting() already does here."""
    server = PGWireServer()
    columns, rows, err = server._handle_show_extended("SHOW NO_SUCH_SETTING")
    assert (columns, rows) == (None, None)
    assert err == ('unrecognized configuration parameter "no_such_setting"', "42704")


def test_show_custom_setting_set_by_the_session():
    server = PGWireServer()
    server._capture_session_var("SET app.region = 'EMEA'")
    columns, rows, err = server._handle_show_extended("SHOW APP.REGION")
    assert err is None
    assert columns[0][0] == "app.region"
    assert rows == [["EMEA"]]
    _c, _r, err = server._handle_show_extended("SHOW APP.UNSET")
    assert err is not None and err[1] == "42704"


def test_listings_follow_only_the_persona_surface():
    cat = _catalogue()
    _c, rows = cat.execute("SELECT relname, relkind FROM pg_class ORDER BY relname")
    listed = {(name, kind) for name, kind in rows}
    # the two relations, their primary-key indexes, and the info views
    assert listed == {
        ("sales", "r"), ("region", "r"), ("sales_pkey", "i"), ("region_pkey", "i"),
        ("model_freshness", "v"), ("model_lineage", "v"), ("model_owners", "v"),
    }
    _c, rows = cat.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'retail' ORDER BY 1"
    )
    assert rows == [["region"], ["sales"]]
    _c, rows = cat.execute("SELECT nspname FROM pg_namespace ORDER BY oid")
    assert [r[0] for r in rows] == ["pg_catalog", "public", "info", "retail", "information_schema"]
    # the built-in types, plus a row type and its array type per listed
    # relation (2 relations + 3 info views), as PostgreSQL creates them
    _c, rows = cat.execute("SELECT count(*) FROM pg_type")
    assert int(rows[0][0]) == len(load_layout().type_rows) + 2 * 5
    _c, rows = cat.execute(
        "SELECT typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
        "WHERE n.nspname = 'retail' ORDER BY 1"
    )
    assert rows == [["_region"], ["_sales"], ["region"], ["sales"]]
    cat.close()


def test_a_hidden_relation_leaves_no_trace():
    cat = CatalogueDB(
        model_names=["sales"], table_columns={"sales": _COLUMNS["sales"]},
        looker_enabled=False, looker_relations={"sales"},
    )
    for statement in (
        "SELECT relname FROM pg_class WHERE relkind IN ('r', 'i')",
        "SELECT attname FROM pg_attribute WHERE attname IN ('order_id', 'amount')",
        "SELECT description FROM pg_description WHERE classoid = 1259 AND objsubid > 0",
        "SELECT conname FROM pg_constraint",
        "SELECT table_name FROM information_schema.columns WHERE table_schema <> 'info'",
    ):
        _c, rows = cat.execute(statement)
        assert rows == [], statement
    cat.close()


def test_comments_are_in_pg_description():
    cat = _catalogue()
    _c, rows = cat.execute(
        "SELECT objsubid, description FROM pg_description WHERE objoid = 16384 ORDER BY objsubid"
    )
    assert rows == [["0", "Sales facts"], ["1", "Order"]]
    cat.close()


def test_query_connection_stays_read_only():
    cat = _catalogue()
    for statement in (
        "DELETE FROM pg_class",
        "INSERT INTO pg_settings (name) VALUES ('x')",
        "CREATE TABLE t (x INTEGER)",
        "ATTACH DATABASE ':memory:' AS other",
    ):
        with pytest.raises(sqlite3.DatabaseError):
            cat._conn.execute(statement)
    cat.close()


def test_template_is_built_once_per_process():
    catalogue_mod._template_database.cache_clear()
    _catalogue().close()
    _catalogue().close()
    assert catalogue_mod._template_database.cache_info().misses == 1


def test_catalogues_do_not_share_rows():
    first = CatalogueDB(model_names=["a"], table_columns={"a": []})
    second = CatalogueDB(model_names=["b"], table_columns={"b": []})
    _c, rows = first.execute("SELECT relname FROM pg_class WHERE relkind = 'r'")
    assert rows == [["a"]]
    _c, rows = second.execute("SELECT relname FROM pg_class WHERE relkind = 'r'")
    assert rows == [["b"]]
    first.close()
    second.close()


def test_unknown_relation_is_an_error_not_an_empty_result():
    cat = _catalogue()
    with pytest.raises(CatalogueQueryError):
        cat.execute("SELECT * FROM pg_catalog.pg_no_such_relation")
    cat.close()
