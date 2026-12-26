"""Tests for MDX Timeline slicer support (Block C)."""
import json
import os
import sqlite3

import asyncpg
import pytest
from datetime import date
from decimal import Decimal
from sqlalchemy.engine import make_url

from src.dax.xmla_server import _mdx_to_sql
from src.dax.member_uname import escape_member_key
from src.dax.mdschema import _rows_levels, _rows_hierarchies, _level_time_type
from shared.connector_qualify import quote_identifier
from shared.typed_member_ref import encode_member_key_token


# ---------------------------------------------------------------------------
# C.1 — Timeline MDX pattern recognition (range operator)
# ---------------------------------------------------------------------------

def test_timeline_month_range_3_months():
    mdx = """
    SELECT {[Measures].[Amount]} ON COLUMNS,
           {[Product].[Product].Members} ON ROWS
    FROM (
        SELECT {[Date].[Calendar].[Month].&[202501]:[Date].[Calendar].[Month].&[202503]} ON COLUMNS
        FROM [demo]
    )
    """
    sql, protocol = _mdx_to_sql(
        mdx,
        [{"name": "Amount", "default_agg": "sum"}],
        [{"name": "Product"}, {"name": "Month", "source_column_id": "col-month"}],
        hierarchy_meta=[{
            "name": "Calendar",
            "levels": [{
                "ordinal": 0,
                "name": "Month",
                "key_attribute": {"id": "col-month", "source": "physical_column"},
            }],
        }],
    )
    assert protocol == "jdbc"
    assert "BETWEEN '202501' AND '202503'" in sql


def test_timeline_year_range():
    mdx = """
    SELECT {[Measures].[Amount]} ON COLUMNS
    FROM (
        SELECT {[Date].[Calendar].[Year].&[2020]:[Date].[Calendar].[Year].&[2024]} ON COLUMNS
        FROM [demo]
    )
    """
    sql, protocol = _mdx_to_sql(
        mdx,
        [{"name": "Amount", "default_agg": "sum"}],
        [{"name": "Year", "source_column_id": "col-year"}],
        hierarchy_meta=[{
            "name": "Calendar",
            "levels": [{
                "ordinal": 0,
                "name": "Year",
                "key_attribute": {"id": "col-year", "source": "physical_column"},
            }],
        }],
    )
    assert protocol == "jdbc"
    assert "BETWEEN '2020' AND '2024'" in sql


def test_timeline_day_range():
    mdx = """
    SELECT {[Measures].[Amount]} ON COLUMNS
    FROM (
        SELECT {[Date].[Calendar].[Day].&[20250101]:[Date].[Calendar].[Day].&[20250115]} ON COLUMNS
        FROM [demo]
    )
    """
    sql, protocol = _mdx_to_sql(
        mdx,
        [{"name": "Amount", "default_agg": "sum"}],
        [{"name": "Day", "source_column_id": "col-day"}],
        hierarchy_meta=[{
            "name": "Calendar",
            "levels": [{
                "ordinal": 0,
                "name": "Day",
                "key_attribute": {"id": "col-day", "source": "physical_column"},
            }],
        }],
    )
    assert protocol == "jdbc"
    assert "BETWEEN '20250101' AND '20250115'" in sql


def test_timeline_combined_with_regular_slicer():
    mdx = """
    SELECT {[Measures].[Amount]} ON COLUMNS,
           {[Product].[Product].Members} ON ROWS
    FROM (
        SELECT {[Date].[Calendar].[Month].&[202501]:[Date].[Calendar].[Month].&[202503]} ON COLUMNS
        FROM [demo]
    )
    WHERE ([Region].[Region].[Europe])
    """
    sql, protocol = _mdx_to_sql(
        mdx,
        [{"name": "Amount", "default_agg": "sum"}],
        [
            {"name": "Product"},
            {"name": "Region"},
            {"name": "Month", "source_column_id": "col-month"},
        ],
        hierarchy_meta=[{
            "name": "Calendar",
            "levels": [{
                "ordinal": 0,
                "name": "Month",
                "key_attribute": {"id": "col-month", "source": "physical_column"},
            }],
        }],
    )
    assert protocol == "jdbc"
    assert "BETWEEN '202501' AND '202503'" in sql
    assert """"Region" = 'Europe'""" in sql


def test_timeline_combined_with_where_report_filter():
    mdx = """
    SELECT {[Measures].[Amount]} ON COLUMNS
    FROM (
        SELECT {[Date].[Calendar].[Month].&[202506]:[Date].[Calendar].[Month].&[202512]} ON COLUMNS
        FROM [demo]
    )
    WHERE ([Product].[Product].[Bikes])
    """
    sql, protocol = _mdx_to_sql(
        mdx,
        [{"name": "Amount", "default_agg": "sum"}],
        [
            {"name": "Product"},
            {"name": "Month", "source_column_id": "col-month"},
        ],
        hierarchy_meta=[{
            "name": "Calendar",
            "levels": [{
                "ordinal": 0,
                "name": "Month",
                "key_attribute": {"id": "col-month", "source": "physical_column"},
            }],
        }],
    )
    assert protocol == "jdbc"
    assert "BETWEEN '202506' AND '202512'" in sql
    assert """"Product" = 'Bikes'""" in sql


def test_timeline_single_member_range():
    mdx = """
    SELECT {[Measures].[Amount]} ON COLUMNS
    FROM (
        SELECT {[Date].[Calendar].[Month].&[202503]:[Date].[Calendar].[Month].&[202503]} ON COLUMNS
        FROM [demo]
    )
    """
    sql, protocol = _mdx_to_sql(
        mdx,
        [{"name": "Amount", "default_agg": "sum"}],
        [{"name": "Month", "source_column_id": "col-month"}],
        hierarchy_meta=[{
            "name": "Calendar",
            "levels": [{
                "ordinal": 0,
                "name": "Month",
                "key_attribute": {"id": "col-month", "source": "physical_column"},
            }],
        }],
    )
    assert protocol == "jdbc"
    assert "BETWEEN '202503' AND '202503'" in sql


# ---------------------------------------------------------------------------
# C.3 — MDSCHEMA metadata for Timelines
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("unit,expected", [
    ("year", "20"), ("quarter", "68"), ("month", "132"), ("week", "260"), ("day", "516"),
])
def test_time_level_type_follows_declared_time_unit(unit, expected):
    assert _level_time_type("Anything", unit) == expected


@pytest.mark.parametrize("name", ["Year", "Quarter", "Month", "Day", "Fiscal Period"])
def test_time_level_type_never_guessed_from_the_level_name(name):
    # Bug-10653: no declared time_unit -> regular level, whatever the name.
    assert _level_time_type(name, None) == "0"


def test_mdschema_levels_time_dimension():
    dims = [{"name": "DateDim", "is_time_dim": True}]
    member_data = {"DateDim": {"members": [
        {"name": "2024", "level": 0},
        {"name": "Q1", "level": 1},
    ]}}
    rows = _rows_levels("demo", dims, member_data)
    data_level = [r for r in rows if r.get("LEVEL_NAME") == "DateDim"]
    assert len(data_level) == 1
    assert data_level[0]["LEVEL_TYPE"] == "0"


def test_mdschema_hierarchies_time_dimension_type():
    dims = [{"name": "DateDim", "is_time_dim": True}]
    rows = _rows_hierarchies("demo", dims)
    dim_rows = [r for r in rows if r.get("HIERARCHY_NAME") == "DateDim"]
    assert len(dim_rows) == 1
    assert dim_rows[0]["DIMENSION_TYPE"] == "1"


def test_mdschema_hierarchies_regular_dimension_type():
    dims = [{"name": "Region", "is_time_dim": False}]
    rows = _rows_hierarchies("demo", dims)
    dim_rows = [r for r in rows if r.get("HIERARCHY_NAME") == "Region"]
    assert len(dim_rows) == 1
    assert dim_rows[0]["DIMENSION_TYPE"] == "3"


# ---------------------------------------------------------------------------
# Ranges combined with other selections, and ranges across parent periods
# ---------------------------------------------------------------------------

_YEAR_MONTH_HIERARCHY = [{
    "name": "Calendar",
    "levels": [
        {
            "ordinal": 0, "name": "Year",
            "key_attribute": {"id": "col-year", "source": "physical_column"},
        },
        {
            "ordinal": 1, "name": "Month",
            "key_attribute": {"id": "col-month", "source": "physical_column"},
        },
    ],
}]


def _year_month_dimensions(data_type: str | None) -> list[dict]:
    dims = [
        {"name": "Year", "source_column_id": "col-year"},
        {"name": "Month", "source_column_id": "col-month"},
    ]
    if data_type:
        for dim in dims:
            dim["data_type"] = data_type
    return dims


def test_timeline_range_and_member_selection_on_one_field_intersect():
    """Bug-10864: a range slicer and ticked members on the same field both apply."""
    mdx = """
    SELECT {[Measures].[Amount]} ON COLUMNS,
           {[Date].[Calendar].[Year].&[2023], [Date].[Calendar].[Year].&[2024]} ON ROWS
    FROM (
        SELECT {[Date].[Calendar].[Year].&[2022]:[Date].[Calendar].[Year].&[2024]} ON COLUMNS
        FROM [demo]
    )
    """
    sql, _protocol = _mdx_to_sql(
        mdx,
        [{"name": "Amount", "default_agg": "sum"}],
        [{"name": "Year", "source_column_id": "col-year"}],
        hierarchy_meta=[{
            "name": "Calendar",
            "levels": [{
                "ordinal": 0, "name": "Year",
                "key_attribute": {"id": "col-year", "source": "physical_column"},
            }],
        }],
    )
    assert """"Year" BETWEEN '2022' AND '2024'""" in sql
    assert """"Year" IN ('2023', '2024')""" in sql


def test_timeline_two_member_lists_on_one_field_still_intersect():
    """The member-list rule is unchanged: only the shared members remain."""
    from src.dax.xmla_server import _merge_mdx_member_filter_scope

    target = {"Year": ["2022", "2023"]}
    _merge_mdx_member_filter_scope(target, {"Year": ["2023", "2024"]}, context="t")
    assert target == {"Year": ["2023"]}
    _merge_mdx_member_filter_scope(target, {"Year": ["2021"]}, context="t")
    assert target == {"Year": []}



def test_timeline_typed_member_restrictions_intersect_without_string_methods():
    from src.dax.xmla_server import _merge_mdx_member_filter_scope

    numeric_range = "\x00BETWEEN\x00[2020,2029]"
    target = {"Year": [2025, None, False, "2025", numeric_range]}
    _merge_mdx_member_filter_scope(
        target,
        {"Year": [2025, None, False, numeric_range]},
        context="typed axis/subselect",
    )
    assert target == {"Year": [numeric_range, 2025, None, False]}

    # Python equality considers False == 0; XMLA typed member identity does not.
    target = {"Year": [False]}
    _merge_mdx_member_filter_scope(target, {"Year": [0]}, context="typed scopes")
    assert target == {"Year": []}

def test_timeline_month_range_across_a_year_boundary_returns_those_months():
    """Bug-10866: November 2023 to February 2024 is four months."""
    import sqlite3

    mdx = """
    SELECT {[Measures].[Amount]} ON COLUMNS
    FROM (
        SELECT {[Date].[Calendar].[Month].&[2023]&[11]:[Date].[Calendar].[Month].&[2024]&[2]} ON COLUMNS
        FROM [demo]
    )
    """
    sql, _protocol = _mdx_to_sql(
        mdx,
        [{"name": "Amount", "default_agg": "sum"}],
        _year_month_dimensions("integer"),
        hierarchy_meta=_YEAR_MONTH_HIERARCHY,
        model_slug="demo",
    )
    with sqlite3.connect(":memory:") as db:
        db.execute('CREATE TABLE demo ("Year" INTEGER, "Month" INTEGER, "Amount" INTEGER)')
        db.executemany(
            "INSERT INTO demo VALUES (?, ?, ?)",
            [
                (2023, 10, 1000), (2023, 11, 1), (2023, 12, 2),
                (2024, 1, 4), (2024, 2, 8), (2024, 3, 2000),
                (2024, 11, 4000), (2023, 2, 8000), (2022, 12, 16000),
            ],
        )
        assert db.execute(sql).fetchall() == [(15,)]


@pytest.mark.parametrize("start,end,month_type", [
    (date(2023, 12, 30), date(2024, 1, 2), "date"),
    (Decimal("12.5"), Decimal("1.5"), "numeric"),
])
def test_cross_parent_typed_range_uses_source_literals(start, end, month_type):
    mdx = (
        "SELECT {[Measures].[Amount]} ON 0 FROM (SELECT {"
        f"[Date].[Calendar].[Month].&[{escape_member_key(2023)}]&[{escape_member_key(start)}]:"
        f"[Date].[Calendar].[Month].&[{escape_member_key(2024)}]&[{escape_member_key(end)}]"
        "} ON 0 FROM [demo])"
    )
    dimensions = _year_month_dimensions(None)
    dimensions[0]["data_type"] = "integer"
    dimensions[1]["data_type"] = month_type
    sql, _ = _mdx_to_sql(
        mdx, [{"name": "Amount", "default_agg": "sum"}], dimensions,
        hierarchy_meta=_YEAR_MONTH_HIERARCHY, model_slug="demo",
    )
    assert '"Year"' in sql and '2023' in sql and '2024' in sql
    assert str(start) in sql and str(end) in sql
    assert "~TessalliteKey" not in sql


@pytest.mark.parametrize("keys,start,end,month_type,expected", [
    ([1, 2, 3, 4, 5], 2, 4, "integer", 14),
    (["A", "B", "C", "D", "E"], "B", "D", "text", 14),
    ([date(2025, 1, day) for day in range(1, 6)],
     date(2025, 1, 2), date(2025, 1, 4), "date", 14),
])
def test_same_parent_typed_range_returns_selected_members(
    keys, start, end, month_type, expected,
):
    from src.dax.mdx_slicer_filters import _RANGE_PREFIX, _RANGE_SEP, _mdx_extract_where_filters
    from src.dax.xmla_server import _build_where_sql_clauses

    range_expr = (
        f"[Date].[Calendar].[Month].&[{escape_member_key(2025)}]&[{escape_member_key(start)}]:"
        f"[Date].[Calendar].[Month].&[{escape_member_key(2025)}]&[{escape_member_key(end)}]"
    )
    dimensions = _year_month_dimensions(None)
    dimensions[0]["data_type"] = "integer"
    dimensions[1]["data_type"] = month_type
    filters = _mdx_extract_where_filters(
        "{" + range_expr + "}", {"Year", "Month"},
        hierarchy_level_dim_map={"calendar": {"year": "Year", "month": "Month"}},
    )
    assert filters["Month"] == [
        f"{_RANGE_PREFIX}{encode_member_key_token(start)}{_RANGE_SEP}{encode_member_key_token(end)}"
    ]

    sql, _ = _mdx_to_sql(
        "SELECT {[Measures].[Amount]} ON 0 FROM (SELECT {" + range_expr + "} ON 0 FROM [demo])",
        [{"name": "Amount", "default_agg": "sum"}], dimensions,
        hierarchy_meta=_YEAR_MONTH_HIERARCHY, model_slug="demo",
    )
    with sqlite3.connect(":memory:") as db:
        db.execute(f'CREATE TABLE demo ("Year" INTEGER, "Month" {month_type}, "Amount" INTEGER)')
        db.executemany(
            "INSERT INTO demo VALUES (?, ?, ?)",
            [(2025, key.isoformat() if isinstance(key, date) else key, 2 ** index)
             for index, key in enumerate(keys)]
            + [(2026, keys[2].isoformat() if isinstance(keys[2], date) else keys[2], 64)],
        )
        clauses = _build_where_sql_clauses(
            filters, lambda name: quote_identifier("postgresql", name),
            {"Year": "integer", "Month": month_type},
        )
        members = db.execute(
            'SELECT "Month" FROM demo WHERE ' + " AND ".join(clauses)
            + ' ORDER BY "Month"'
        ).fetchall()
        assert [row[0] for row in members] == [
            key.isoformat() if isinstance(key, date) else key for key in keys[1:4]
        ]
        assert db.execute(sql).fetchall() == [(expected,)]


@pytest.mark.asyncio
async def test_same_parent_jsonb_timeline_range_returns_numeric_members_only():
    """Numeric JSONB bounds must not turn into similarly displayed text keys."""
    from src.dax.mdx_slicer_filters import _mdx_extract_where_filters
    from src.dax.xmla_server import _build_where_sql_clauses

    raw_url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not raw_url:
        pytest.skip("requires a PostgreSQL test connection")
    url = make_url(raw_url)
    range_expr = (
        f"[Date].[Calendar].[Month].&[{escape_member_key(2025)}]&[{escape_member_key(3)}]:"
        f"[Date].[Calendar].[Month].&[{escape_member_key(2025)}]&[{escape_member_key(10)}]"
    )
    filters = _mdx_extract_where_filters(
        range_expr, {"Year", "Month"},
        hierarchy_level_dim_map={"calendar": {"year": "Year", "month": "Month"}},
    )
    clauses = _build_where_sql_clauses(
        filters, lambda name: quote_identifier("postgresql", name),
        {"Year": "integer", "Month": "jsonb"},
    )
    query = (
        'WITH timeline_rows("Year", "Month", "Amount") AS (VALUES '
        "(2025, '2'::jsonb, 2), (2025, '3'::jsonb, 3), "
        "(2025, '10'::jsonb, 10), (2025, '11'::jsonb, 11), "
        "(2025, '\"3\"'::jsonb, 103), (2025, '\"10\"'::jsonb, 110), "
        "(2026, '3'::jsonb, 203)) "
        'SELECT "Amount" FROM timeline_rows WHERE '
        + " AND ".join(clauses) + ' ORDER BY "Amount"'
    )
    connection = await asyncpg.connect(
        host=url.host, port=url.port or 5432, database=url.database,
        user=url.username, password=url.password,
    )
    try:
        amounts = [row[0] for row in await connection.fetch(query)]
        assert amounts == [3, 10], amounts
    finally:
        await connection.close()


def test_range_distinguishes_numeric_and_text_parent_keys():
    from src.dax.mdx_slicer_filters import _CORRELATED_FILTER_KEY, _mdx_extract_where_filters

    expression = (
        "{[Date].[Calendar].[Month].&[" + escape_member_key(3) + "]&[2]:"
        "[Date].[Calendar].[Month].&[" + escape_member_key("3") + "]&[4]}"
    )
    filters = _mdx_extract_where_filters(
        expression, {"Year", "Month"},
        hierarchy_level_dim_map={"calendar": {"year": "Year", "month": "Month"}},
    )
    assert "Month" not in filters
    assert json.loads(filters[_CORRELATED_FILTER_KEY][0]) == {"range": {
        "dims": ["Year", "Month"],
        "start": [encode_member_key_token(3), "2"],
        "end": [encode_member_key_token("3"), "4"],
    }}


def test_typed_same_parent_range_reaches_kpi_filter_as_values():
    from src.dax.mdx_slicer_filters import _mdx_extract_where_filters
    from src.dax.xmla_server import _translate_kpi_slicer_filters

    where_expr = (
        "[Date].[Calendar].[Month].&[" + escape_member_key(2025) + "]&["
        + escape_member_key(2) + "]:"
        "[Date].[Calendar].[Month].&[" + escape_member_key(2025) + "]&["
        + escape_member_key(4) + "]"
    )
    level_map = {"calendar": {"year": "Year", "month": "Month"}}
    filters = _mdx_extract_where_filters(
        where_expr, {"Year", "Month"}, hierarchy_level_dim_map=level_map,
    )
    assert _translate_kpi_slicer_filters(
        filters,
        [{"id": "year-id", "name": "Year"}, {"id": "month-id", "name": "Month"}],
    ) == [
        {"dimension_id": "month-id", "operator": "between", "values": [2, 4]},
        {"dimension_id": "year-id", "operator": "eq", "value": 2025},
    ]


def test_typed_boolean_and_numeric_member_filters_stay_distinct():
    from src.dax.mdx_slicer_filters import _mdx_extract_where_filters

    expression = (
        "{[payload].[payload].&[" + escape_member_key(True) + "], "
        "[payload].[payload].&[" + escape_member_key(1) + "]}"
    )
    filters = _mdx_extract_where_filters(expression, {"payload"})
    assert filters["payload"] == [True, 1]


def test_decoded_text_that_looks_like_a_typed_token_stays_text():
    from src.dax.mdx_literals import _where_literal
    from src.dax.member_uname import parse_member_uname

    text_key = "~TessalliteKey:v1:~i:MjAyNQ"
    reference = f"[D].[D].&[{escape_member_key(text_key)}]"
    decoded = parse_member_uname(reference)[3][0]
    assert _where_literal(decoded, "text") == f"'{text_key}'"


def test_timeline_range_across_parents_needs_keys_with_a_declared_order():
    """Text keys have no declared period order, so the range is refused with
    a message that says what to do."""
    mdx = """
    SELECT {[Measures].[Amount]} ON COLUMNS
    FROM (
        SELECT {[Date].[Calendar].[Month].&[2023]&[Nov]:[Date].[Calendar].[Month].&[2024]&[Feb]} ON COLUMNS
        FROM [demo]
    )
    """
    with pytest.raises(ValueError, match="Select the periods individually"):
        _mdx_to_sql(
            mdx,
            [{"name": "Amount", "default_agg": "sum"}],
            _year_month_dimensions("varchar"),
            hierarchy_meta=_YEAR_MONTH_HIERARCHY,
            model_slug="demo",
        )
