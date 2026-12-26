"""Bug-10539 L4 — catalogue helper functions have PostgreSQL semantics.

Spec R5 (section 2 item 4). Expected values were taken from PostgreSQL 15.19
(t20-lane3-pg, 2026-09-30) for the same calls. A call to an unregistered
function fails naming it.

Execution scope: isolated (in-memory SQLite). Tier: T1.
"""
from __future__ import annotations

import pytest

from src.jdbc import catalogue_functions as fns
from src.jdbc.catalogue import CatalogueDB, CatalogueQueryError


@pytest.fixture()
def cat():
    catalogue = CatalogueDB(
        model_names=["sales", "region"],
        table_columns={
            "sales": [
                {"name": "order_id", "data_type": "bigint", "is_primary_key": True,
                 "description": "Order number"},
                {"name": "region_code", "data_type": "text"},
            ],
            "region": [{"name": "region_code", "data_type": "text", "is_primary_key": True}],
        },
        table_descriptions={"sales": "Sales facts"},
        table_foreign_keys={"sales": [{
            "column_name": "region_code", "foreign_table_name": "region",
            "foreign_column_name": "region_code",
        }]},
        tenant_slug="acme",
        table_project_slug={"sales": "retail", "region": "retail"},
    )
    yield catalogue
    catalogue.close()


def _one(cat, expression):
    """Evaluate one expression the way a catalogue statement would."""
    _cols, rows = cat.execute(f"SELECT {expression} FROM pg_catalog.pg_database LIMIT 1")
    return rows[0][0]


@pytest.mark.parametrize("oid, typmod, expected", [
    (23, None, "integer"), (23, -1, "integer"),
    (1043, None, "character varying"), (1043, 14, "character varying(10)"),
    (1042, None, "character"), (1042, -1, "bpchar"), (1042, 9, "character(5)"),
    (1700, None, "numeric"), (1700, 1179654, "numeric(18,2)"),
    (1184, None, "timestamp with time zone"), (1114, 3, "timestamp(3) without time zone"),
    (1083, None, "time without time zone"), (1266, 2, "time(2) with time zone"),
    (18, None, '"char"'), (19, None, "name"), (1009, None, "text[]"),
    (1015, 14, "character varying(10)[]"), (22, None, "int2vector"), (16, None, "boolean"),
    (701, None, "double precision"), (700, None, "real"), (2205, None, "regclass"),
    (99999, None, "???"), (1003, None, "name[]"), (114, None, "json"),
])
def test_format_type(cat, oid, typmod, expected):
    mod = "NULL" if typmod is None else str(typmod)
    assert _one(cat, f"format_type({oid}, {mod})") == expected


def test_format_type_qualifies_types_outside_the_search_path(cat):
    assert _one(cat, "format_type('information_schema.sql_identifier'::regtype, NULL)") == (
        "information_schema.sql_identifier"
    )


@pytest.mark.parametrize("size, expected", [
    (0, "0 bytes"), (10239, "10239 bytes"), (10240, "10 kB"), (10485248, "10 MB"),
    (1000000, "977 kB"), (-10240, "-10 kB"), (123456789012, "115 GB"),
    (4611686018427387904, "4096 PB"),
])
def test_pg_size_pretty(size, expected):
    assert fns.pg_size_pretty(size) == expected


@pytest.mark.parametrize("name, expected", [
    ("abc", "abc"), ("Abc", '"Abc"'), ("select", '"select"'), ("a b", '"a b"'),
    ('a"b', '"a""b"'), ("_x1", "_x1"), ("x$y", '"x$y"'), ("1x", '"1x"'),
])
def test_quote_ident(name, expected):
    assert fns.quote_ident(name) == expected


@pytest.mark.parametrize("number, expected", [(0, "SQL_ASCII"), (6, "UTF8"), (8, "LATIN1"), (41, "SHIFT_JIS_2004"), (99, "")])
def test_pg_encoding_to_char(number, expected):
    assert fns.pg_encoding_to_char(number) == expected


def test_array_functions(cat):
    assert _one(cat, "array_to_string('{a,NULL,b}'::text[], ',')") == "a,b"
    assert _one(cat, "array_to_string('{a,NULL,b}'::text[], ',', '*')") == "a,*,b"
    assert _one(cat, "array_upper('{1,2,3}'::int[], 1)") == "3"
    assert _one(cat, "array_upper('1 2'::int2vector, 1)") == "1"
    assert _one(cat, "array_lower('1 2'::int2vector, 1)") == "0"
    assert _one(cat, "('1 2'::int2vector)[0]") == "1"
    assert _one(cat, "cardinality('{}'::int[])") == "0"
    assert _one(cat, "array_length('{}'::int[], 1)") is None


def test_session_and_version_functions(cat):
    _cols, rows = cat.execute(
        "SELECT version(), current_database(), current_schema(), current_user, session_user, "
        "current_catalog, current_setting('max_index_keys'), pg_get_userbyid(10), "
        "pg_get_userbyid(99999)"
    )
    version, *rest = rows[0]
    assert version.startswith("PostgreSQL 15.")
    assert rest == ["acme", "public", "tessallite", "tessallite", "acme", "32",
                    "tessallite", "unknown (OID=99999)"]


def test_current_setting_unknown_parameter(cat):
    with pytest.raises(CatalogueQueryError, match='unrecognized configuration parameter "nope"'):
        cat.execute("SELECT current_setting('nope')")
    assert _one(cat, "current_setting('nope', true)") is None


def test_descriptions(cat):
    assert _one(cat, "obj_description('retail.sales'::regclass, 'pg_class')") == "Sales facts"
    assert _one(cat, "obj_description('retail.sales'::regclass)") == "Sales facts"
    assert _one(cat, "obj_description(11, 'pg_namespace')") == "system catalog schema"
    assert _one(cat, "obj_description('retail.sales'::regclass, 'pg_namespace')") is None
    assert _one(cat, "col_description('retail.sales'::regclass, 1)") == "Order number"
    assert _one(cat, "col_description('retail.sales'::regclass, 2)") is None
    assert _one(cat, "shobj_description(1, 'pg_database')") is None


def test_constraint_and_index_definitions(cat):
    _cols, rows = cat.execute(
        "SELECT conname, pg_get_constraintdef(oid), pg_get_constraintdef(oid, true) "
        "FROM pg_constraint ORDER BY conname"
    )
    assert rows == [
        ["region_pkey", "PRIMARY KEY (region_code)", "PRIMARY KEY (region_code)"],
        ["sales_fkey_1", "FOREIGN KEY (region_code) REFERENCES retail.region(region_code)",
         "FOREIGN KEY (region_code) REFERENCES retail.region(region_code)"],
        ["sales_pkey", "PRIMARY KEY (order_id)", "PRIMARY KEY (order_id)"],
    ]
    _cols, rows = cat.execute(
        "SELECT pg_get_indexdef(indexrelid), pg_get_indexdef(indexrelid, 1, false) "
        "FROM pg_index WHERE indrelid = 'retail.sales'::regclass"
    )
    assert rows == [["CREATE UNIQUE INDEX sales_pkey ON retail.sales USING btree (order_id)", "order_id"]]
    assert _one(cat, "pg_get_constraintdef(1)") is None


def test_privileges_read_only(cat):
    assert _one(cat, "has_table_privilege('retail.sales', 'SELECT')") == "t"
    assert _one(cat, "has_table_privilege('tessallite', 'retail.sales', 'select')") == "t"
    assert _one(cat, "has_table_privilege('retail.sales'::regclass, 'INSERT')") == "f"
    assert _one(cat, "has_table_privilege('retail.sales', 'INSERT, SELECT')") == "t"
    assert _one(cat, "has_table_privilege('retail.sales', 'SELECT WITH GRANT OPTION')") == "f"
    assert _one(cat, "has_table_privilege(99999, 'SELECT')") is None
    assert _one(cat, "has_schema_privilege('retail', 'USAGE')") == "t"
    assert _one(cat, "has_schema_privilege('retail', 'CREATE')") == "f"
    assert _one(cat, "has_database_privilege('acme', 'CONNECT')") == "t"
    assert _one(cat, "has_any_column_privilege('retail.sales', 'SELECT')") == "t"
    assert _one(cat, "has_column_privilege('retail.sales', 'order_id', 'SELECT')") == "t"
    assert _one(cat, "has_column_privilege('retail.sales', 'order_id', 'UPDATE')") == "f"
    with pytest.raises(CatalogueQueryError, match="does not exist"):
        cat.execute("SELECT has_table_privilege('retail.not_listed', 'SELECT') FROM pg_class")
    with pytest.raises(CatalogueQueryError, match="unrecognized privilege type"):
        cat.execute("SELECT has_table_privilege('retail.sales', 'FLY') FROM pg_class")


def test_visibility_follows_the_search_path(cat):
    assert _one(cat, "pg_table_is_visible('pg_class'::regclass)") == "t"
    assert _one(cat, "pg_table_is_visible('retail.sales'::regclass)") == "f"
    assert _one(cat, "pg_table_is_visible(99999)") is None
    assert _one(cat, "pg_type_is_visible(23)") == "t"
    assert _one(cat, "pg_type_is_visible('information_schema.sql_identifier'::regtype)") == "f"
    assert _one(cat, "pg_function_is_visible('int4recv'::regproc)") == "t"


def test_to_reg_functions_return_null_for_unknown_names(cat):
    assert _one(cat, "to_regclass('retail.sales')") == "retail.sales"
    assert _one(cat, "to_regclass('nope')") is None
    assert _one(cat, "to_regtype('integer')") == "integer"
    assert _one(cat, "to_regtype('nope')") is None
    with pytest.raises(CatalogueQueryError, match='relation "nope" does not exist'):
        cat.execute("SELECT 'nope'::regclass FROM pg_class")


def test_quote_literal(cat):
    assert _one(cat, "quote_literal('a''b')") == "'a''b'"
    assert fns.quote_literal("a\\b") == "E'a\\\\b'"


def test_unregistered_function_is_named(cat):
    with pytest.raises(CatalogueQueryError, match="function pg_stat_get_live_tuples is not supported"):
        cat.execute("SELECT pg_stat_get_live_tuples(oid) FROM pg_class")


@pytest.mark.parametrize("value, pattern, insensitive, expected", [
    ("pg_class", "^pg_", 0, 1),
    ("Pg_Class", "^pg_", 0, 0),
    ("Pg_Class", "^pg_", 1, 1),
    ("sales", "^(sales)$", 0, 1),
    ("sales_2024", "^(sales)$", 0, 0),
    ("tbl_2024", "^tbl_[0-9]{4}$", 0, 1),
    ("tbl_202", "^tbl_[0-9]{4}$", 0, 0),
    ("order id", "\\bid", 0, 1),
    ("orderid", "\\bid", 0, 0),
    ("x1", "\\d", 0, 1),
    ("abd", "[^a-c]", 0, 1),
    ("abc", "[^a-c]", 0, 0),
    ("hello", "h(e|a)l+o", 0, 1),
    ("ABC", "(?i)abc", 0, 1),
    ("ab\n", "b$", 0, 1),
    ("", "^$", 0, 1),
    (None, "a", 0, None),
    # Case folding beyond lower()/upper(): final, small and capital sigma.
    ("\u03c2", "\u03c3", 1, 1),
    ("\u03c3", "\u03c2", 1, 1),
    ("\u03c2", "[\u03c3x]", 1, 1),
    ("\u03a3", "[\u03c2]", 1, 1),
    ("\u03c2", "[^\u03c3]", 1, 0),
    ("\u03c2", "[^\u03c3]", 0, 1),
    ("\u03c2", "\u03c3", 0, 0),
])
def test_regex_match(value, pattern, insensitive, expected):
    assert fns.pg_regex_match(value, pattern, insensitive) == expected


def test_case_insensitive_regex_filters_catalogue_rows(cat):
    _cols, rows = cat.execute(
        "SELECT nspname FROM pg_catalog.pg_namespace "
        "WHERE nspname = 'pg_catalog' AND '\u03c2' ~* '\u03c3'"
    )
    assert rows == [["pg_catalog"]]


@pytest.mark.parametrize("pattern, sqlstate", [
    ("(a", "2201B"),
    ("a{0,60000}", "2201B"),
    ("(a)\\1", "0A000"),
    ("a(?=b)", "0A000"),
])
def test_regex_refusals(pattern, sqlstate):
    with pytest.raises(fns.CatalogueFunctionError) as info:
        fns.pg_regex_match("ab", pattern, 0)
    assert info.value.sqlstate == sqlstate
