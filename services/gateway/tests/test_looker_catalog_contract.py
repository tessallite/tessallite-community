"""License-free PostgreSQL catalogue contract required by Looker products."""
from __future__ import annotations

from src.jdbc.catalogue import CatalogueDB
from src.jdbc import protocol


NAMES = ["modelx__payment_transaction", "modelx__dim_account_type"]
COLUMNS = {
    NAMES[0]: [
        {"name": "payment_id", "data_type": "bigint", "is_nullable": False, "is_primary_key": True},
        {"name": "amount", "data_type": "numeric(18, 2)", "is_primary_key": False},
        {"name": "rounded_amount", "data_type": "numeric(17, -2)", "is_primary_key": False},
        {"name": "ratio", "data_type": "float8", "is_primary_key": False},
        {"name": "memo", "data_type": "text", "is_primary_key": False},
    ],
    NAMES[1]: [{"name": "account_type_code", "data_type": "varchar", "is_primary_key": True}],
}


def _make_catalogue(**kwargs):
    return CatalogueDB(
        model_names=NAMES,
        table_columns=COLUMNS,
        **kwargs,
    )


def _row_as_dict(columns: list[tuple[str, int]], row: list) -> dict[str, object]:
    return {column[0]: value for column, value in zip(columns, row, strict=True)}


def test_pg_proc_lists_supported_aggregate_functions() -> None:
    cat = _make_catalogue()
    result = cat.execute("SELECT * FROM pg_catalog.pg_proc")
    assert result is not None
    columns, rows = result
    by_name = {
        row["proname"]: row
        for row in (_row_as_dict(columns, values) for values in rows)
    }
    aggregates = {"sum", "avg", "min", "max", "count", "count_distinct"}
    assert aggregates <= set(by_name)
    # Beyond the aggregates, pg_proc also carries per-type *recv functions
    # (Bug-5552/5553: Npgsql resolves typreceive by joining pg_proc) — but
    # nothing else.
    extras = set(by_name) - aggregates
    assert extras and all(name.endswith("recv") for name in extras)
    assert all(
        row["pronargs"] == "1" and row["proisagg"] == "t"
        for name, row in by_name.items()
        if name in aggregates
    )
    assert by_name["sum"]["prorettype"] == "1700"
    assert by_name["count"]["prorettype"] == "20"
    cat.close()


def test_pg_type_exposes_categories_elements_and_relation_ids() -> None:
    cat = _make_catalogue()
    result = cat.execute("SELECT * FROM pg_catalog.pg_type")
    assert result is not None
    columns, rows = result
    by_name = {
        row["typname"]: row
        for row in (_row_as_dict(columns, values) for values in rows)
    }
    assert by_name["numeric"]["typcategory"] == "N"
    assert by_name["text"]["typcategory"] == "S"
    assert by_name["date"]["typcategory"] == "D"
    assert by_name["bool"]["typcategory"] == "B"
    assert by_name["numeric"]["typelem"] == "0"
    assert by_name["numeric"]["typrelid"] == "0"
    assert by_name["numeric"]["typnotnull"] == "f"
    cat.close()


def test_catalogue_preserves_numeric_precision_and_scale() -> None:
    """Check the catalogue's signed numeric declaration for Bug-17768."""
    cat = _make_catalogue()
    result = cat.execute(
        "SELECT * FROM information_schema.columns "
        "WHERE table_name = 'modelx__payment_transaction'"
    )
    assert result is not None
    columns, rows = result
    by_column = {
        row["column_name"]: row
        for row in (_row_as_dict(columns, values) for values in rows)
    }
    assert by_column["payment_id"]["numeric_precision"] == "64"
    assert by_column["payment_id"]["numeric_scale"] == "0"
    assert by_column["payment_id"]["is_nullable"] == "NO"
    assert by_column["amount"]["data_type"] == "numeric"
    assert by_column["amount"]["numeric_precision"] == "18"
    assert by_column["amount"]["numeric_scale"] == "2"
    assert by_column["rounded_amount"]["numeric_precision"] == "17"
    assert by_column["rounded_amount"]["numeric_scale"] == "2046"
    assert by_column["ratio"]["numeric_precision"] == "53"
    assert by_column["memo"]["numeric_precision"] is None
    result = cat.execute(
        "SELECT atttypmod, format_type(atttypid, atttypmod) "
        "FROM pg_catalog.pg_attribute WHERE attname = 'rounded_amount'"
    )
    assert result is not None
    _, rows = result
    assert rows == [["1116162", "numeric(17,-2)"]]
    cat.close()


def test_bug_10309_information_schema_data_type_uses_sql_standard_names() -> None:
    """PostgreSQL puts the SQL-standard name in data_type and the internal name
    in udt_name. Power BI types a column from data_type; "float8" was unknown
    to it, so visuals over such columns never folded."""
    cat = _make_catalogue()
    result = cat.execute(
        "SELECT * FROM information_schema.columns "
        "WHERE table_name = 'modelx__payment_transaction'"
    )
    assert result is not None
    columns, rows = result
    by_column = {
        row["column_name"]: row
        for row in (_row_as_dict(columns, values) for values in rows)
    }
    assert by_column["ratio"]["data_type"] == "double precision"
    assert by_column["ratio"]["udt_name"] == "float8"
    assert by_column["payment_id"]["data_type"] == "bigint"
    assert by_column["payment_id"]["udt_name"] == "int8"
    assert by_column["memo"]["data_type"] == "text"
    cat.close()


def test_information_schema_reports_array_data_type_and_element_identity() -> None:
    columns = {
        "modelx": [
            {"name": "tags", "data_type": "text[]"},
            {"name": "counts", "data_type": "integer[]"},
            {"name": "amounts", "data_type": "numeric[]"},
            {"name": "label", "data_type": "text"},
            {"name": "total", "data_type": "numeric"},
            {"name": "count", "data_type": "integer"},
        ],
    }
    cat = CatalogueDB(model_names=["modelx"], table_columns=columns)
    try:
        _cols, info_rows = cat.execute(
            "SELECT column_name, data_type, udt_name FROM information_schema.columns "
            "WHERE table_name = 'modelx' ORDER BY ordinal_position"
        )
        assert [tuple(row) for row in info_rows] == [
            ("tags", "ARRAY", "_text"),
            ("counts", "ARRAY", "_int4"),
            ("amounts", "ARRAY", "_numeric"),
            ("label", "text", "text"),
            ("total", "numeric", "numeric"),
            ("count", "integer", "int4"),
        ]
        _cols, attribute_rows = cat.execute(
            "SELECT a.attname, a.atttypid, t.typname, t.typelem "
            "FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid "
            "WHERE a.attrelid = 16384 AND a.attnum > 0 ORDER BY a.attnum"
        )
        assert [tuple(row) for row in attribute_rows] == [
            ("tags", "1009", "_text", "25"),
            ("counts", "1007", "_int4", "23"),
            ("amounts", "1231", "_numeric", "1700"),
            ("label", "25", "text", "0"),
            ("total", "1700", "numeric", "0"),
            ("count", "23", "int4", "0"),
        ]
    finally:
        cat.close()


def test_pg_class_reports_key_index_and_row_estimate() -> None:
    cat = CatalogueDB(
        model_names=NAMES,
        table_columns=COLUMNS,
        table_row_estimates={NAMES[0]: 2500},
    )
    result = cat.execute("SELECT * FROM pg_class")
    assert result is not None
    columns, rows = result
    by_table = {
        row["relname"]: row
        for row in (_row_as_dict(columns, values) for values in rows)
    }
    assert by_table[NAMES[0]]["relhasindex"] == "t"
    assert by_table[NAMES[0]]["reltuples"] == "2500.0"  # SQLite returns float as string
    assert by_table[NAMES[0]]["relhasrules"] == "f"
    assert by_table[NAMES[0]]["relhastriggers"] == "f"
    cat.close()


def test_pg_settings_reports_looker_required_values() -> None:
    cat = _make_catalogue()
    result = cat.execute("SELECT * FROM pg_settings")
    assert result is not None
    columns, rows = result
    settings = {
        row["name"]: row["setting"]
        for row in (_row_as_dict(columns, values) for values in rows)
    }
    assert int(settings["max_identifier_length"]) >= 63
    assert settings["standard_conforming_strings"] == "on"
    cat.close()


def test_startup_status_reports_server_version_number(monkeypatch) -> None:
    # Bug-10539: the number follows the generated layout's source version
    # (PostgreSQL 15.x), the same value pg_settings and SHOW report.
    from src.jdbc.pg_catalogue_layout import load_layout

    monkeypatch.delenv("GATEWAY_PG_VERSION", raising=False)
    num = load_layout().server_version_num
    assert num.startswith("15") and len(num) == 6
    startup = protocol.startup_sequence(pid=9)
    assert b"server_version_num\x00" + num.encode() + b"\x00" in startup
    assert b"server_version\x00" + load_layout().server_version.encode() + b"\x00" in startup
