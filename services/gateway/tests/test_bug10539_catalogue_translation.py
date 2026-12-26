"""Bug-10539 L3 — catalogue statements are translated by sqlglot, not regexes.

Spec R4: ``_transform_sql`` transpiles PostgreSQL to SQLite with sqlglot and
the project extension (``shared.sqlglot_pg_catalogue``); a statement that
cannot be translated fails with ``CatalogueQueryError`` naming the construct.
Each construct the former regex pipeline handled keeps a test here, and the
result carries PostgreSQL's column names and type OIDs.

Execution scope: isolated (in-memory SQLite). Tier: T2.
"""
from __future__ import annotations

import logging

import pytest
import sqlglot

from shared.sqlglot_compat import PgCataloguePostgres
from shared.sqlglot_pg_catalogue import cast_target_name
from src.jdbc.catalogue import CatalogueDB, CatalogueQueryError, _transform_sql
from src.jdbc.catalogue_sql import REGCLASS, _Resolver

_COLUMNS = {
    "sales": [
        {"name": "order_id", "data_type": "bigint", "is_primary_key": True},
        {"name": "region_code", "data_type": "text"},
        {"name": "amount", "data_type": "numeric(18,2)", "kind": "measure"},
    ],
    "region": [{"name": "region_code", "data_type": "text", "is_primary_key": True}],
}
_FOREIGN_KEYS = {"sales": [{
    "column_name": "region_code", "foreign_table_name": "region",
    "foreign_column_name": "region_code",
}]}


@pytest.fixture()
def cat():
    catalogue = CatalogueDB(
        model_names=["sales", "region"],
        table_columns=_COLUMNS,
        table_foreign_keys=_FOREIGN_KEYS,
        tenant_slug="acme",
        table_project_slug={"sales": "retail", "region": "retail"},
    )
    yield catalogue
    catalogue.close()


def _rows(cat, sql):
    return cat.execute(sql)[1]


def _const(cat, sql):
    """A FROM-less statement: the gateway evaluates it with the same engine."""
    return cat.evaluate_constant_select(sql)


def test_partition_ancestors_union_values_resolves_regclass():
    sql = (
        "SELECT pg_catalog.pg_partition_ancestors('16384') "
        "UNION ALL VALUES ('16384'::pg_catalog.regclass)"
    )
    columns = _Resolver().query(sqlglot.parse_one(sql, read=PgCataloguePostgres), None)
    assert [column.oid for column in columns] == [REGCLASS]


@pytest.mark.parametrize("sql", [
    "SELECT pg_catalog.unmapped_result('16384') UNION ALL SELECT '16384'::pg_catalog.regclass",
    "SELECT '16384'::pg_catalog.regclass UNION ALL SELECT pg_catalog.unmapped_result('16384')",
])
def test_unmapped_function_result_defers_to_known_set_branch(sql):
    columns = _Resolver().query(sqlglot.parse_one(sql, read=PgCataloguePostgres), None)
    assert [column.oid for column in columns] == [REGCLASS]


@pytest.mark.parametrize("invalid", ["2020-13-45", "2020/13/45"])
def test_temporal_set_literal_uses_date_validator(cat, invalid):
    """Bug-13390: an unknown UNION date must validate before SQLite executes it."""
    sql = f"SELECT DATE '2020-01-01' UNION ALL SELECT '{invalid}'"
    with pytest.raises(CatalogueQueryError) as exc:
        _const(cat, sql)
    assert exc.value.sqlstate in ("22007", "22008")


def test_valid_temporal_set_literal_keeps_date_result(cat):
    """Bug-13390: valid unknown date input remains a DATE set output."""
    columns, rows = _const(
        cat, "SELECT DATE '2020-01-01' UNION ALL SELECT '2020-01-02'",
    )
    assert columns[0][1] == 1082
    assert rows == [["2020-01-01"], ["2020-01-02"]]


# ---------------------------------------------------------------------------
# Constructs of the former regex pipeline
# ---------------------------------------------------------------------------

def test_regex_match_operators(cat):
    assert _rows(cat, "SELECT nspname FROM pg_namespace WHERE nspname ~ '^pg_' ORDER BY 1") == [["pg_catalog"]]
    names = {r[0] for r in _rows(cat, "SELECT nspname FROM pg_namespace WHERE nspname !~ '^pg_'")}
    assert "pg_catalog" not in names and "retail" in names
    assert _rows(cat, "SELECT nspname FROM pg_namespace WHERE nspname ~* '^RETAIL$'") == [["retail"]]
    assert "retail" not in {r[0] for r in _rows(cat, "SELECT nspname FROM pg_namespace WHERE nspname !~* '^RETAIL$'")}
    # psql's spelling
    assert _rows(cat, "SELECT relname FROM pg_class WHERE relname OPERATOR(pg_catalog.~) '^(sales)$'") == [["sales"]]


def test_current_schemas_subscript(cat):
    columns, rows = cat.execute("SELECT (pg_catalog.current_schemas(true))[1]")
    assert columns == [("current_schemas", 19)] and rows == [["pg_catalog"]]
    columns, rows = cat.execute("SELECT current_schemas(false)")
    assert columns == [("current_schemas", 1003)] and rows == [["{public}"]]


def test_expandarray_primary_key_shape(cat):
    sql = (
        "SELECT result.KEY_SEQ, result.COLUMN_NAME, result.PK_NAME FROM (SELECT a.attname AS COLUMN_NAME, "
        "(information_schema._pg_expandarray(i.indkey)).n AS KEY_SEQ, ci.relname AS PK_NAME, "
        "information_schema._pg_expandarray(i.indkey) AS KEYS, a.attnum AS A_ATTNUM "
        "FROM pg_catalog.pg_class ct JOIN pg_catalog.pg_attribute a ON (ct.oid = a.attrelid) "
        "JOIN pg_catalog.pg_index i ON (a.attrelid = i.indrelid) "
        "JOIN pg_catalog.pg_class ci ON (ci.oid = i.indexrelid) "
        "WHERE ct.relname = 'sales' AND i.indisprimary) result "
        "WHERE result.A_ATTNUM = (result.KEYS).x"
    )
    columns, rows = cat.execute(sql)
    assert columns == [("key_seq", 23), ("column_name", 19), ("pk_name", 19)]
    assert rows == [["1", "order_id", "sales_pkey"]]


def test_bare_boolean_column_and_boolean_literals(cat):
    assert _rows(cat, "SELECT count(*) FROM pg_index i WHERE i.indisprimary") == [["2"]]
    assert _rows(cat, "SELECT count(*) FROM pg_index WHERE indisprimary = 't'") == [["2"]]
    assert _rows(cat, "SELECT count(*) FROM pg_index WHERE indisprimary = true") == [["2"]]
    assert _rows(cat, "SELECT count(*) FROM pg_index WHERE NOT indisprimary") == [["0"]]
    columns, rows = cat.execute("SELECT indisprimary, indisunique::text FROM pg_index LIMIT 1")
    assert columns == [("indisprimary", 16), ("indisunique", 25)]
    assert rows == [["t", "true"]]


def test_schema_qualified_and_quoted_relations(cat):
    for sql in (
        'SELECT relname FROM "pg_catalog"."pg_class" WHERE relname = \'sales\'',
        "SELECT relname FROM pg_catalog.pg_class WHERE relname = 'sales'",
        "SELECT pg_class.relname FROM pg_class WHERE pg_class.relname = 'sales'",
    ):
        assert _rows(cat, sql) == [["sales"]]
    assert _rows(cat, "SELECT tables.table_name FROM information_schema.tables WHERE table_name = 'sales'") == [["sales"]]
    assert _rows(cat, 'SELECT count(*) FROM "information_schema"."columns" WHERE table_name = \'sales\'') == [["3"]]
    assert _rows(cat, "SELECT model_name FROM info.model_owners ORDER BY 1") == [["region"], ["sales"]]


def test_any_and_all_over_arrays(cat):
    assert _rows(cat, "SELECT relname FROM pg_class WHERE relname = ANY(ARRAY['sales','x']) ") == [["sales"]]
    assert _rows(cat, "SELECT relname FROM pg_class WHERE relkind = 'r' AND relname <> ALL ('{sales,x}'::text[])") == [["region"]]
    assert _rows(cat, "SELECT attname FROM pg_attribute a JOIN pg_constraint c ON a.attrelid = c.conrelid "
                       "WHERE c.contype = 'p' AND a.attnum = ANY(c.conkey) AND c.conname = 'sales_pkey'") == [["order_id"]]
    assert _rows(cat, "SELECT relname FROM pg_class WHERE oid = ANY (SELECT indrelid FROM pg_index) ORDER BY 1") == [["region"], ["sales"]]


def test_array_constructor_and_subscripts(cat):
    columns, rows = _const(cat, "SELECT ARRAY['a','b c'], (ARRAY[3,4])[2]")
    assert columns == [("array", 1009), ("array", 23)]
    assert rows == [['{a,"b c"}', "4"]]
    # int2vector subscripts are zero-based, arrays one-based
    assert _rows(cat, "SELECT indkey[0], conkey[1] FROM pg_index i JOIN pg_constraint c ON c.conindid = i.indexrelid "
                       "WHERE c.conname = 'sales_pkey'") == [["1", "1"]]


def test_casts(cat):
    """Bug-13387: bare CHAR and quoted internal char keep distinct catalogue types."""
    columns, rows = cat.execute(
        "SELECT 'pg_class'::regclass::oid, 'retail.sales'::regclass, 23::regtype, 'int4'::regtype::oid, "
        "'1043'::regtype::text, typreceive, 'x'::name, '5'::int4 + 1 FROM pg_type WHERE oid = 23"
    )
    assert [c[1] for c in columns] == [26, 2205, 2206, 26, 25, 24, 19, 23]
    assert rows == [["1259", "retail.sales", "integer", "23", "character varying", "int4recv", "x", "6"]]
    assert _rows(cat, "SELECT count(*) FROM pg_type WHERE typinput = 'array_in'::regproc") != [["0"]]
    # Bug-13387: the quoted internal type and bare character(1) have distinct OIDs.
    for spelling, target, oid in (
        ('"char"', "char", 18), ("char", "bpchar", 1042),
        ("character", "bpchar", 1042), ("char(2)", "bpchar", 1042),
    ):
        statement = f"SELECT 'x'::{spelling} AS value"
        cast = next(sqlglot.parse_one(statement, read=PgCataloguePostgres).find_all(sqlglot.exp.Cast))
        assert cast_target_name(cast.args["to"]) == target
        assert _const(cat, statement) == ([("value", oid)], [["x"]])


def test_ilike_is_case_insensitive_and_like_is_not(cat):
    assert _rows(cat, "SELECT table_name FROM information_schema.tables WHERE table_name ILIKE 'SAL%'") == [["sales"]]
    assert _rows(cat, "SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'SAL%'") == []
    assert " LIKE " in _transform_sql("SELECT 1 WHERE x ILIKE 'y'").upper()


_LIKE_PATTERN_CASES = [
    (r"'s4_persona' LIKE 's4\_persona'", "t"),
    (r"'s4Xpersona' LIKE 's4\_persona'", "f"),
    (r"'s4_persona' LIKE 's4_persona'", "t"),
    (r"'rate%literal' LIKE 'rate\%literal'", "t"),
    (r"'path\name' LIKE 'path\\name'", "t"),
    (r"'S4_PERSONA' ILIKE 's4\_persona'", "t"),
    (r"'s4Xpersona' NOT LIKE 's4\_persona'", "t"),
    (r"'s4_persona' LIKE 's4!_persona' ESCAPE '!'", "t"),
    (r"'s4_persona' LIKE 's4\_persona' ESCAPE '!'", "f"),
]


@pytest.mark.parametrize(("predicate", "answer"), _LIKE_PATTERN_CASES)
def test_metadata_like_patterns_preserve_postgres_escapes(cat, predicate, answer):
    # Bug-11054: pgJDBC escapes literal underscores in getColumns patterns.
    columns, rows = _const(cat, f"SELECT {predicate} AS matches")
    assert columns == [("matches", 16)]
    assert rows == [[answer]]


def test_sql_value_functions(cat):
    columns, rows = cat.execute("SELECT session_user, current_user, current_catalog, current_schema, current_schema()")
    assert columns == [("session_user", 19), ("current_user", 19), ("current_catalog", 19),
                       ("current_schema", 19), ("current_schema", 19)]
    assert rows == [["tessallite", "tessallite", "acme", "public", "public"]]


def test_pg_get_keywords(cat):
    columns, rows = cat.execute("SELECT * FROM pg_catalog.pg_get_keywords() WHERE word = 'select'")
    assert [c[0] for c in columns] == ["word", "catcode", "barelabel", "catdesc", "baredesc"]
    assert rows[0][:2] == ["select", "R"]


def test_npgsql_enum_order_by_output_column(cat):
    # ORDER BY a bare output name resolves to the output column (PostgreSQL),
    # although pg_enum and pg_type both have an oid column.
    assert _rows(cat, "SELECT pg_type.oid, enumlabel FROM pg_enum JOIN pg_type ON pg_type.oid=enumtypid "
                       "ORDER BY oid, enumsortorder") == []


def test_npgsql_range_subtype(cat):
    sql = (
        "SELECT a.typname, CASE WHEN a.typtype='r' THEN rngsubtype ELSE 0 END AS elemoid "
        "FROM pg_type AS a LEFT OUTER JOIN pg_type AS b ON (b.oid = a.typelem) "
        "LEFT OUTER JOIN pg_range ON (pg_range.rngtypid = a.oid) WHERE a.oid = 23"
    )
    assert _rows(cat, sql) == [["int4", "0"]]


def test_public_schema_probe_sees_project_relations(cat):
    assert _rows(cat, "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' "
                       "ORDER BY 1") == [["region"], ["sales"]]
    assert _rows(cat, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1") == [["region"], ["sales"]]


def test_e_strings_and_standard_strings(cat):
    assert _const(cat, "SELECT E'a\\\\b', 'a\\b', E'it\\'s'")[1] == [["a\\b", "a\\b", "it's"]]
    assert _rows(cat, "SELECT relname FROM pg_class WHERE relname LIKE E'sa\\\\_es'") == []
    assert _rows(cat, "SELECT relname FROM pg_class WHERE relname LIKE 's_les' ESCAPE '\\'") == [["sales"]]


def test_collate_c_is_accepted(cat):
    assert _rows(cat, 'SELECT relname COLLATE "C" FROM pg_class WHERE relname = \'sales\' '
                       "ORDER BY relname COLLATE pg_catalog.default") == [["sales"]]


# ---------------------------------------------------------------------------
# pgjdbc 42.7.8 getImportedKeys / getExportedKeys (Jaspersoft Studio,
# 2026-09-30): generate_series(...) pos(n) and con.conkey[pos.n]. Text from
# PgDatabaseMetaData.getImportedExportedKeys, REL42.7.8, with the driver's
# DatabaseMetaData constants and getMaxIndexKeys() (32) inlined.
# ---------------------------------------------------------------------------
_PGJDBC_KEYS = (
    "SELECT current_database() AS \"PKTABLE_CAT\", pkn.nspname AS \"PKTABLE_SCHEM\", pkc.relname AS \"PKTABLE_NAME\", pka.attname AS \"PKCOLUMN_NAME\", "
    "current_database() AS \"FKTABLE_CAT\", fkn.nspname AS \"FKTABLE_SCHEM\", fkc.relname AS \"FKTABLE_NAME\", fka.attname AS \"FKCOLUMN_NAME\", "
    "pos.n AS \"KEY_SEQ\", "
    "CASE con.confupdtype  WHEN 'c' THEN 0 WHEN 'n' THEN 2 WHEN 'd' THEN 4 WHEN 'r' THEN 1 WHEN 'p' THEN 1 WHEN 'a' THEN 3 ELSE NULL END AS \"UPDATE_RULE\", "
    "CASE con.confdeltype  WHEN 'c' THEN 0 WHEN 'n' THEN 2 WHEN 'd' THEN 4 WHEN 'r' THEN 1 WHEN 'p' THEN 1 WHEN 'a' THEN 3 ELSE NULL END AS \"DELETE_RULE\", "
    "con.conname AS \"FK_NAME\", pkic.relname AS \"PK_NAME\", "
    "CASE  WHEN con.condeferrable AND con.condeferred THEN 5 WHEN con.condeferrable THEN 6 ELSE 7 END AS \"DEFERRABILITY\" "
    " FROM  pg_catalog.pg_namespace pkn, pg_catalog.pg_class pkc, pg_catalog.pg_attribute pka, "
    " pg_catalog.pg_namespace fkn, pg_catalog.pg_class fkc, pg_catalog.pg_attribute fka, "
    " pg_catalog.pg_constraint con, "
    " pg_catalog.generate_series(1, 32) pos(n), "
    " pg_catalog.pg_class pkic"
    " WHERE pkn.oid = pkc.relnamespace AND pkc.oid = pka.attrelid AND pka.attnum = con.confkey[pos.n] AND con.confrelid = pkc.oid "
    " AND fkn.oid = fkc.relnamespace AND fkc.oid = fka.attrelid AND fka.attnum = con.conkey[pos.n] AND con.conrelid = fkc.oid "
    " AND con.contype = 'f' "
    "AND (pkic.relkind = 'i' OR pkic.relkind = 'I')"
    " AND pkic.oid = con.conindid "
)


def test_pgjdbc_imported_keys(cat):
    sql = _PGJDBC_KEYS + " AND fkn.nspname = 'retail' AND fkc.relname = 'sales' ORDER BY pkn.nspname,pkc.relname, con.conname,pos.n"
    columns, rows = cat.execute(sql)
    assert [c[0] for c in columns] == [
        "PKTABLE_CAT", "PKTABLE_SCHEM", "PKTABLE_NAME", "PKCOLUMN_NAME", "FKTABLE_CAT",
        "FKTABLE_SCHEM", "FKTABLE_NAME", "FKCOLUMN_NAME", "KEY_SEQ", "UPDATE_RULE",
        "DELETE_RULE", "FK_NAME", "PK_NAME", "DEFERRABILITY",
    ]
    assert [c[1] for c in columns] == [19, 19, 19, 19, 19, 19, 19, 19, 23, 23, 23, 19, 19, 23]
    assert rows == [[
        "acme", "retail", "region", "region_code", "acme", "retail", "sales", "region_code",
        "1", "3", "3", "sales_fkey_1", "region_pkey", "7",
    ]]


def test_pgjdbc_exported_keys(cat):
    sql = _PGJDBC_KEYS + " AND pkn.nspname = 'retail' AND pkc.relname = 'region' ORDER BY fkn.nspname,fkc.relname,con.conname,pos.n"
    rows = _rows(cat, sql)
    assert [(r[2], r[6], r[7]) for r in rows] == [("region", "sales", "region_code")]


# Bug-12842 / Bug-12843: Power BI's PostgreSQL navigator reads relationships
# and nullability from information_schema.

def test_power_bi_navigator_imports_the_relationship(cat):
    rows = _rows(cat, (
        "select pkcol.COLUMN_NAME, fkcol.TABLE_NAME, fkcol.COLUMN_NAME, fkcol.ORDINAL_POSITION, "
        "fkcon.CONSTRAINT_NAME from (select distinct constraint_catalog, constraint_schema, "
        "unique_constraint_schema, constraint_name, unique_constraint_name "
        "from INFORMATION_SCHEMA.REFERENTIAL_CONSTRAINTS) fkcon "
        "inner join INFORMATION_SCHEMA.KEY_COLUMN_USAGE fkcol on fkcon.CONSTRAINT_SCHEMA = fkcol.CONSTRAINT_SCHEMA "
        "and fkcon.CONSTRAINT_NAME = fkcol.CONSTRAINT_NAME "
        "inner join INFORMATION_SCHEMA.KEY_COLUMN_USAGE pkcol on fkcon.UNIQUE_CONSTRAINT_SCHEMA = pkcol.CONSTRAINT_SCHEMA "
        "and fkcon.UNIQUE_CONSTRAINT_NAME = pkcol.CONSTRAINT_NAME "
        "where pkcol.TABLE_SCHEMA = 'retail' and pkcol.TABLE_NAME = 'region' "
        "and pkcol.ORDINAL_POSITION = fkcol.ORDINAL_POSITION"
    ))
    assert [[str(v) for v in r] for r in rows] == [["region_code", "sales", "region_code", "1", "sales_fkey_1"]]


def test_primary_key_columns_are_not_nullable(cat):
    rows = _rows(cat, (
        "select COLUMN_NAME, IS_NULLABLE from INFORMATION_SCHEMA.columns "
        "where TABLE_SCHEMA = 'retail' and TABLE_NAME = 'sales' order by ORDINAL_POSITION"
    ))
    assert [list(r) for r in rows] == [["order_id", "NO"], ["region_code", "YES"], ["amount", "YES"]]


def test_generate_series_and_unnest(cat):
    columns, rows = _const(cat, "SELECT s.i FROM pg_catalog.generate_series(1, 3) AS s(i)")
    assert columns == [("i", 23)] and rows == [["1"], ["2"], ["3"]]
    columns, rows = _const(cat, "SELECT u.x FROM unnest(ARRAY['a','b']) AS u(x)")
    assert columns == [("x", 25)] and rows == [["a"], ["b"]]


# Expected values recorded from PostgreSQL 15 (Bug-19761).
@pytest.mark.parametrize("sql, expected", [
    ("SELECT unnest(ARRAY['a','b','c']) AS x, generate_subscripts(ARRAY[7,8], 1) AS o, 5 AS k",
     [["a", "1", "5"], ["b", "2", "5"], ["c", None, "5"]]),
    ("SELECT pg_catalog.unnest('3 5'::int2vector) AS x, generate_subscripts('3 5'::int2vector, 1) AS o",
     [["3", "0"], ["5", "1"]]),
    # psycopg 3 binds the dimension; an array has no second one
    ("SELECT generate_subscripts('3 5'::int2vector, '1'::INTEGER) AS o", [["0"], ["1"]]),
    ("SELECT unnest(ARRAY[4]) AS x, generate_subscripts(ARRAY[4,6], 2) AS o", [["4", None]]),
    ("SELECT unnest(ARRAY[4,6]) + 1", [["5"], ["7"]]),
    ("SELECT array_agg(g.n > 1 ORDER BY g.n DESC) AS a, array_agg(DISTINCT g.n > 0) AS b, "
     "bool_and(g.n > 1) AS c, bool_or(g.n > 1) AS d FROM generate_series(1, 3) AS g(n)",
     [["{t,t,f}", "{t}", "f", "t"]]),
    ("SELECT json_build_object('a', 1, 'b', true, 'c', 'x\"y', 'd', NULL)",
     [['{"a" : 1, "b" : true, "c" : "x\\"y", "d" : null}']]),
])
def test_set_functions_of_a_select_list_run_side_by_side(cat, sql, expected):
    rows = _rows(cat, f"SELECT q.* FROM ({sql}) AS q, pg_catalog.pg_class c WHERE c.relname = 'sales'")
    assert [[None if v is None else str(v) for v in row] for row in rows] == expected


# ---------------------------------------------------------------------------
# Fail closed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sql, construct", [
    ("SELECT relname FROM pg_class WHERE relname OPERATOR(pg_catalog.@@) 'x'", "OPERATOR(pg_catalog.@@)"),
    ('SELECT relname COLLATE "de_DE" FROM pg_class', 'COLLATE "de_DE"'),
    ("SELECT (ARRAY[1,2,3])[1:2] FROM pg_class", "array slice"),
    ("SELECT 'x'::no_such_type FROM pg_class", "no_such_type"),
    ("SELECT * FROM pg_catalog.pg_no_such_relation", "pg_no_such_relation"),
])
def test_untranslatable_construct_is_named(cat, sql, construct, caplog):
    with caplog.at_level(logging.WARNING, logger="src.jdbc.catalogue"):
        with pytest.raises(CatalogueQueryError) as info:
            cat.execute(sql)
    assert construct in str(info.value)
    assert any(sql[:40] in record.getMessage() for record in caplog.records)


def test_unknown_function_is_named(cat):
    with pytest.raises(CatalogueQueryError, match="pg_no_such_function"):
        cat.execute("SELECT pg_catalog.pg_no_such_function(1)")


def test_failure_log_keeps_long_statements(cat, caplog):
    padding = " ".join(f"'{i}' AS c{i}," for i in range(300))
    sql = f"SELECT {padding} relname FROM pg_class WHERE relname OPERATOR(pg_catalog.@@) 'x'"
    assert len(sql) > 3000
    with caplog.at_level(logging.WARNING, logger="src.jdbc.catalogue"):
        with pytest.raises(CatalogueQueryError):
            cat.execute(sql)
    assert any("@@" in record.getMessage() for record in caplog.records)
