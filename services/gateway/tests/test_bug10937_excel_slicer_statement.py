"""Bug-10937: Excel draws a slicer with a statement that declares its own sets.

    WITH SET __XLSlice0 AS { [Measures].[base_amount] }
         SET __XLExistingMembers AS NonEmpty(<level>.members, __XLSlice0)
         ...
         MEMBER [Measures].[__XLRelated] AS
           Intersect(<hierarchy>.currentmember, __XLExistingRangeMembers).Count
         SET __XLTargetSet AS SubSet(Union(...), 0, 1000)
    SELECT { [Measures].[__XLRelated] } ON 0, __XLTargetSet ON 1 FROM [cube]

The gateway did not know a statement's own sets. Evaluating one by name found
no measure and no field, and such a statement was run over every measure of
the model -- which fails as soon as the persona can see a measure that needs a
period (the administrator), and answered nonsense when it did not fail.

Driven through the real ``_handle_execute`` with the model-service and
query-router boundaries faked. The fake router refuses a period-to-date
measure asked without a period exactly as the live router does, so any query
that reads a measure the statement did not name fails the test.

Test escape: no test or real-Excel scenario drew a slicer; ``WITH SET`` was
only ever exercised through two statement-specific recognisers.
Guard: this file and tests/excel-xmla scenario 39. Tier: T2.
"""
from __future__ import annotations

import os
import re
import sqlite3
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from inspect import isawaitable
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest
from defusedxml import ElementTree as ET

from modely_excel_support import flat_member_name
from shared.typed_member_ref import encode_member_key_token
from src.dax import mdx_slicer_filters, ts_mdx_parser, xmla_server
from src.dax.member_uname import escape_member_key
from src.dax.mdx_member_in_set import match_member_in_set
from src.dax.mdx_statement_sets import has_statement_sets, resolve_statement_sets
from src.router_client import MEASURE_UNDEFINED_AT_GRAIN, QueryRouterError

CUBE = "modely"
H = "[Dimensions].[country]"
LEVEL = f"{H}.[country]"

# Catalogue order puts a period-to-date measure first: it must never be read
# for a statement that did not name it.
_MEASURES = [
    {"id": "m0", "name": "Total ytd", "default_agg": "sum",
     "variant_kind": "ytd", "variant_of_measure_id": "m1"},
    {"id": "m1", "name": "base_amount", "default_agg": "sum"},
    {"id": "m2", "name": "fee_amount", "default_agg": "sum"},
]
_DIMENSIONS = [{"id": "d1", "name": "country"}]

# country -> measure values; None is a member with no value for that measure.
_DATA = {
    "AE": {"base_amount": 10.0, "fee_amount": None},
    "DE": {"base_amount": 20.0, "fee_amount": None},
    "EG": {"base_amount": None, "fee_amount": 5.0},
    "FR": {"base_amount": None, "fee_amount": None},
}


def slicer_statement(slice_set: str = "{ [Measures].[base_amount] }") -> str:
    """The statement Excel sent on 2026-10-07 (gateway log), line breaks kept."""
    return (
        "with\r\n"
        f" set __XLSlice0 as {slice_set}\r\n"
        " set __XLExistingMembers as \r\nNonEmpty(\r\n"
        f"{LEVEL}.members,\r\n__XLSlice0)\r\n\r\n\r\n"
        " set __XLExistingRangeMembers as SubSet(__XLExistingMembers, 0, 1000)\r\n"
        " set __XLNonExistingRangeMembers as \r\n"
        "Iif(__XLExistingRangeMembers.Count = 1000, \r\n\t{},  \r\n"
        f"\tSubSet( Except({LEVEL}.members, __XLExistingMembers),  \r\n"
        "\t\t\tiif (0 - __XLExistingMembers.Count < 0, 0, 0 - __XLExistingMembers.Count), \r\n"
        "\t\t\t1000 ) \r\n\t)\r\n"
        f"member [Measures].[__XLRelated] as Intersect( {H}.currentmember, "
        "__XLExistingRangeMembers ).Count\r\n"
        " set __XLTargetSet as SubSet(Union(__XLExistingRangeMembers, "
        "__XLNonExistingRangeMembers), 0, 1000)\r\n"
        "select { [Measures].[__XLRelated] } on 0, \r\n__XLTargetSet on 1 \r\n"
        f"from [{CUBE}] \r\ncell properties value"
    )


def _fake_router(sql: str) -> dict:
    select = sql.split(" FROM ", 1)[0]
    if '"Total ytd"' in select:
        raise QueryRouterError(
            "Period-aware time variant requires a time dimension in the query "
            "grain; none was found.", 422,
            error_type=MEASURE_UNDEFINED_AT_GRAIN, measures=("Total ytd",),
        )
    measures = [m for m in ("base_amount", "fee_amount") if f'"{m}"' in select]
    countries = list(_DATA)
    in_list = re.search(r'"country"\s+IN\s*\(([^)]*)\)', sql)
    if in_list:
        wanted = re.findall(r"'([^']*)'", in_list.group(1))
        countries = [c for c in countries if c in wanted]
    equals = re.search(r'"country"\s*=\s*\'([^\']*)\'', sql)
    if equals:
        countries = [c for c in countries if c == equals.group(1)]
    if '"country"' not in select:
        row = {}
        for m in measures:
            present = [_DATA[c][m] for c in countries if _DATA[c][m] is not None]
            row[m] = sum(present) if present else None
        return {"columns": list(row), "rows": [row]}
    return {
        "columns": ["country", *measures],
        "rows": [{"country": c, **{m: _DATA[c][m] for m in measures}} for c in countries],
    }


async def _execute(
    statement: str, monkeypatch, measures=None, *,
    dimensions=_DIMENSIONS, hierarchies=(), query=_fake_router,
):
    sqls: list[str] = []

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", None, None

    async def fake_resolve_model_slug(*a, **kw):
        return CUBE

    async def fake_measures(*a, **kw):
        return list(_MEASURES if measures is None else measures)

    async def fake_dims(*a, **kw):
        return list(dimensions)

    async def fake_hierarchies(*a, **kw):
        return list(hierarchies)

    async def fake_empty(*a, **kw):
        return []

    async def fake_execute_query(sql, model_id, tenant_slug, jwt_token,
                                 protocol="dax", **_kw):
        sqls.append(sql)
        result = query(sql)
        if isawaitable(result):
            result = await result
        return {
            "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1,
            "truncated": False, **result,
        }

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", fake_resolve_model_slug)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_dims)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_hierarchies)
    monkeypatch.setattr(xmla_server, "get_model_named_sets", fake_empty)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)

    escaped = statement.replace("&", "&amp;").replace("<", "&lt;")
    envelope = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body><Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
    <Command><Statement>{escaped}</Statement></Command>
    <Properties><PropertyList><Catalog>{CUBE}</Catalog></PropertyList></Properties>
  </Execute></soap:Body>
</soap:Envelope>"""
    method_el = xmla_server._find_method(ET.fromstring(envelope))
    resp = await xmla_server._handle_execute(
        method_el, tenant_slug="demo", jwt_token="tok", session_id="",
    )
    return resp.body.decode("utf-8", "replace"), sqls


def _axis_members(body: str, axis: str) -> list[str]:
    found = re.search(rf'<Axis name="{axis}">(.*?)</Axis>', body, re.DOTALL)
    return [
        u.replace("&amp;", "&")
        for u in re.findall(r"<UName>(.*?)</UName>", found.group(1) if found else "")
    ]


def _cells(body: str) -> dict[int, tuple[str, str]]:
    """``{ordinal: (xsi type, text)}``."""
    return {
        int(ordinal): (kind, text)
        for ordinal, kind, text in re.findall(
            r'<Cell CellOrdinal="(\d+)"><Value xsi:type="([^"]+)">(.*?)</Value>',
            body,
        )
    }


def _measures_read(sqls: list[str]) -> set[str]:
    return {
        m["name"] for m in _MEASURES for sql in sqls
        if f'"{m["name"]}"' in sql.split(" FROM ", 1)[0]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selection, expected",
    [
        ("Iif(1=1, {[Date].[Cal].[All]}, {[Date].[Cal].[Year].&[2025]})", -380),
        (
            "Iif(Count(Intersect({[Dimensions].[Region].[US]}, {[Region].[Region].&[US]})) = 1, "
            "{([Region].[Region].&[US], [Product].[Product].&[A]), "
            "([Region].[Region].&[UK], [Product].[Product].&[B])}, "
            "{([Region].[Region].&[US], [Product].[Product].&[B])})",
            80,
        ),
        ("CrossJoin({}, {[Region].[Region].&[US]})", None),
        ("Union({}, {}, ALL)", None),
        ("Distinct(Union({}, Union({}, {}, ALL), ALL))", None),
        ("Union(Union({}, {}, ALL), {[Region].[Region].&[US]}, ALL)", 70),
        (
            "Union(CrossJoin({}, {[Region].[Region].&[US]}), "
            "{[Region].[Region].&[UK]})",
            80,
        ),
        ("Union([Region].[Region].Members, {[Region].[Region].&[US]})", -380),
        ("Union({[Region].[Region].&[US]}, Distinct([Region].[Region].Members), ALL)", -380),
        ("Union([Region].[Region].Members, {[Region].[Region].&[1]})", "ambiguous"),
        ("Union({[Region].[Region].&[1]}, Distinct([Region].[Region].Members), ALL)", "ambiguous"),
        (
            f"Union([Region].[Region].Members, {{{flat_member_name('[Region].[Region]', 'unlisted')}}})",
            "could not be resolved",
        ),
        ("NonEmpty(CrossJoin({}, {[Region].[Region].&[US]}))", None),
        (
            "NonEmpty(CrossJoin({[Region].[Region].&[US], [Region].[Region].&[UK]}, "
            "{[Product].[Product].&[A], [Product].[Product].&[B]}), {[Measures].[Eligible]})",
            80,
        ),
        (
            "Union(NonEmpty(CrossJoin({[Region].[Region].&[US]}, {})), "
            "{[Region].[Region].&[UK]})",
            80,
        ),
        (
            "NonEmpty([Product].[Product].Members, CrossJoin("
            "{[Region].[Region].&[US], [Region].[Region].&[UK]}, {[Measures].[Ratio]}))",
            120,
        ),
        (
            "NonEmpty([Product].[Product].Members, CrossJoin("
            "{[Region].[Region].[All]}, {[Measures].[Ratio]}))",
            None,
        ),
        (
            "NonEmpty(Filter([Product].[Product].Members, [Measures].[Sales] > 100), CrossJoin("
            "{[Region].[Region].&[US], [Region].[Region].&[UK]}, {[Measures].[Ratio]}))",
            120,
        ),
        (
            "NonEmpty(Filter([Product].[Product].Members, [Measures].[Sales] > 100), "
            "{([Region].[Region].&[US], [Measures].[Ratio])})",
            120,
        ),
    ],
    ids=["conditional-all", "conditional-tuple", "empty-crossjoin", "empty-union-all", "nested-empty-union-all",
         "union-with-empty-union-all", "union-with-empty-crossjoin",
         "full-level-first", "full-level-last", "ambiguous-member-last",
         "ambiguous-member-first", "missing-typed-alternative", "nonempty-empty-product",
         "nonempty-correlated-product", "union-nonempty-empty", "nonempty-cancelling-coordinates",
         "nonempty-cancelled-all-coordinate", "nonempty-filtered-candidates",
         "nonempty-filtered-candidates-single-coordinate"],
)
async def test_subselect_executes_only_the_selected_population(monkeypatch, selection, expected):
    """Bug-15538 and Bug-15551: the Sales cell uses exactly the selected subcube."""
    dimensions = [
        {"id": name, "name": name, "source_column_id": name}
        for name in ("year_dim", "month_dim", "Region", "Product")
    ]
    hierarchy = {
        "id": "calendar", "name": "Cal",
        "xmla_dimension_unique_name": "[Date]",
        "xmla_hierarchy_unique_name": "[Date].[Cal]",
        "levels": [
            {"ordinal": index, "name": level,
             "key_attribute": {"id": dim, "source": "physical_column"}}
            for index, (level, dim) in enumerate((("Year", "year_dim"), ("Month", "month_dim")))
        ],
    }
    statement = (
        "SELECT {[Measures].[Sales]} ON COLUMNS "
        f"FROM (SELECT {selection} ON COLUMNS FROM [{CUBE}])"
    )
    if "[Measures].[Ratio]" in selection:
        statement = (
            "WITH MEMBER [Measures].[Ratio] AS '[Measures].[Sales] / [Measures].[Denominator]' "
            + statement
        )
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.execute(
            f"CREATE TABLE {CUBE} (year_dim TEXT, month_dim TEXT, "
            "Region, Product TEXT, Sales INTEGER, Eligible INTEGER, Denominator INTEGER)"
        )
        db.executemany(
            f"INSERT INTO {CUBE} VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("2025", "12", "US", "A", 60, 0, 1),
                ("2025", "1", "UK", "B", 20, 1, None),
                ("2026", "12", "US", "B", 10, None, None),
                ("2026", "1", "UK", "A", 60, None, -1),
                ("2027", "1", "CA", "C", -537, None, None),
                ("2027", "1", None, "C", 7, None, None),
                ("2027", "1", 1, "C", 0, None, None),
                ("2027", "1", "1", "C", 0, None, None),
            ],
        )

        def query(sql):
            result = db.execute(sql)
            return {
                "columns": [column[0] for column in result.description],
                "rows": [dict(row) for row in result.fetchall()],
            }

        body, sqls = await _execute(
            statement, monkeypatch,
            measures=[
                {"id": "sales", "name": "Sales", "default_agg": "sum"},
                {"id": "eligible", "name": "Eligible", "default_agg": "sum"},
                {"id": "denominator", "name": "Denominator", "default_agg": "sum"},
            ],
            dimensions=dimensions, hierarchies=[hierarchy], query=query,
        )
    if isinstance(expected, str):
        assert "Fault" in body and expected in body, body
        if expected == "ambiguous":
            assert "typed unique name" in body, body
        assert not any('"Sales"' in sql and "GROUP BY" not in sql for sql in sqls)
        return
    assert "Fault" not in body, (body, sqls)
    assert _axis_members(body, "Axis0") == ["[Measures].[Sales]"]
    assert sqls
    cells = _cells(body)
    if expected is None:
        assert cells == {}, body
    else:
        assert float(cells[0][1]) == expected


@pytest.fixture
def spark_connection(monkeypatch):
    from cryptography.fernet import Fernet

    from shared.config.settings import get_settings
    from shared.security.credential_crypto import encrypt_json

    host = os.environ.get("ACCEPTANCE_SPARK_HOST")
    if not host:
        pytest.skip("requires the isolated Spark Thrift source")
    monkeypatch.setattr(get_settings(), "CREDENTIAL_ENCRYPTION_KEY", Fernet.generate_key().decode())
    return SimpleNamespace(
        connection_type="hadoop_spark", config={"time_zone": "America/New_York"},
        encrypted_credentials=encrypt_json({
            "host": host, "port": int(os.environ.get("ACCEPTANCE_SPARK_PORT", "10000")),
        }),
    )


@pytest.mark.asyncio
async def test_slicer_selects_each_spark_timestamp_in_a_local_overlap(monkeypatch, spark_connection):
    from shared.connector_qualify import transpile_preview_sql
    from shared.source_executor import execute_routed_query
    from shared.spark_timestamp_result import SparkInstant
    from src.dax.member_uname import canonical_member_uname, parse_member_uname

    source = """
        WITH modely AS (
            SELECT * FROM VALUES
                (TIMESTAMP '2026-11-01T05:30:00.123456Z', 11),
                (TIMESTAMP '2026-11-01T06:30:00.123456Z', 29)
            AS source(Occurred, Sales)
        )
    """

    visible_sales = None

    async def query(sql):
        visible_source = source
        if visible_sales is not None:
            visible_source = source.replace(
                "AS source(Occurred, Sales)", f"AS source(Occurred, Sales) WHERE Sales = {visible_sales}",
            )
        rows, _, columns = await execute_routed_query(
            spark_connection, visible_source + transpile_preview_sql("hadoop_spark", sql),
            member_timestamp_identity=True,
        )
        captions = {}
        if any(isinstance(row.get("Occurred"), SparkInstant) for row in rows):
            columns.append("Occurred__caption")
            captions["Occurred"] = "Occurred__caption"
            for row in rows:
                row["Occurred__caption"] = str(row["Occurred"])
        # Cross the router's JSON datetime and caption boundary before rendering XMLA.
        return {"columns": columns, "rows": [
            {key: value.isoformat() if isinstance(value, datetime) else value
             for key, value in row.items()} for row in rows
        ], "caption_columns": captions}

    scope = {
        "measures": [{"id": "sales", "name": "Sales", "default_agg": "sum"}],
        "dimensions": [{"id": "occurred", "name": "Occurred", "data_type": "TIMESTAMP"}],
        "query": query,
    }
    discovered, _ = await _execute(
        "SELECT {[Measures].[Sales]} ON 0, "
        "NON EMPTY [Occurred].[Occurred].Members ON 1 FROM [modely]",
        monkeypatch, **scope,
    )
    assert "Fault" not in discovered, discovered
    first, second = _axis_members(discovered, "Axis1")
    for member, hour, expected in [(first, 5, 11), (second, 6, 29)]:
        assert parse_member_uname(member)[-1] == [datetime(2026, 11, 1, hour, 30, 0, 123456, tzinfo=UTC)]
        sliced, _ = await _execute(
            f"SELECT {{[Measures].[Sales]}} ON 0 FROM [modely] WHERE ({member})",
            monkeypatch, **scope,
        )
        assert "Fault" not in sliced, sliced
        assert float(_cells(sliced)[0][1]) == expected
    hierarchy, _, _, keys = parse_member_uname(first)
    caption = "2026-11-01 01:30:00.123456"
    legacy_key = f"{hierarchy}.&[{caption}]"
    legacy_caption = f"{hierarchy}.[{caption}]"
    select = "SELECT {[Measures].[Sales]} ON 0"
    for query_text in (
        f"{select} FROM [modely] WHERE ({legacy_key})",
        f"{select} FROM [modely] WHERE ({hierarchy} . &[{caption}])",
        f"{select} FROM (SELECT {{{legacy_caption}}} ON 0 FROM [modely])",
        f"{select} FROM [modely] WHERE ({hierarchy}.[Occurred].[{caption}])",
        f'{select} FROM [modely] WHERE (StrToMember("{legacy_caption}"))',
        f"WITH SET [Saved] AS {{{legacy_key}}} {select} FROM [modely] WHERE ([Saved])",
        f"WITH MEMBER {hierarchy}.[Saved] AS 'Aggregate({{{legacy_key}}})' "
        f"{select} FROM [modely] WHERE ({hierarchy}.[Saved])",
    ):
        refused, sqls = await _execute(query_text, monkeypatch, **scope)
        assert "Fault" in refused and "typed unique name" in refused, (query_text, refused, sqls)
        assert not any('WHERE "Occurred"' in sql for sql in sqls)

    old_member = canonical_member_uname(
        hierarchy, "Occurred", [keys[0].replace(tzinfo=None)], is_multi_level=False,
    )
    refused, sqls = await _execute(
        f"SELECT {{[Measures].[Sales]}} ON 0 FROM [modely] WHERE ({old_member})",
        monkeypatch, **scope,
    )
    assert "Fault" in refused and "Select the member again" in refused, refused
    assert not _cells(refused)
    assert not any('"Sales"' in sql for sql in sqls)

    visible_sales = 29
    for legacy in (legacy_key, legacy_caption):
        selected, _ = await _execute(f"{select} FROM [modely] WHERE ({legacy})", monkeypatch, **scope)
        assert "Fault" not in selected, selected
        assert float(_cells(selected)[0][1]) == 29


@pytest.mark.asyncio
async def test_discover_and_execute_restore_spark_timestamp_paths(monkeypatch, spark_connection):
    """Bug-16773: Discover and Execute agree on saved local timestamps."""
    from shared.connector_qualify import transpile_preview_sql
    from shared.source_executor import execute_routed_query
    from src.dax.member_uname import canonical_member_uname

    source = """
        WITH modely AS (
            SELECT * FROM VALUES
                (TIMESTAMP '2026-11-01T05:30:00Z', TIMESTAMP '2026-11-01T05:45:00Z', 11),
                (TIMESTAMP '2026-11-01T06:30:00Z', TIMESTAMP '2026-11-01T05:45:00Z', 29),
                (TIMESTAMP '2026-11-01T06:30:00Z', TIMESTAMP '2026-11-01T06:45:00Z', 53)
            AS source(Started, Occurred, Sales)
            WHERE Sales <> {excluded}
        )
    """
    excluded = 0
    columns_by_level = ("Started", "Occurred")
    hierarchy = "[Hierarchies].[Clock]"
    scope = {
        "measures": [{"id": "sales", "name": "Sales", "default_agg": "sum"}],
        "dimensions": [
            {"id": name, "name": name, "data_type": "TIMESTAMP", "source_column_id": name}
            for name in columns_by_level
        ],
        "hierarchies": [{
            "id": "clock", "name": "Clock",
            "levels": [
                {"ordinal": index, "name": name,
                 "key_attribute": {"id": name, "source": "physical_column"}}
                for index, name in enumerate(columns_by_level)
            ],
        }],
    }

    async def read(sql):
        return await execute_routed_query(
            spark_connection,
            source.format(excluded=excluded) + transpile_preview_sql("hadoop_spark", sql),
            member_timestamp_identity=True,
        )

    async def query(sql):
        rows, _, columns = await read(sql)
        return {"columns": columns, "rows": [
            {name: value.isoformat() if isinstance(value, datetime) else value
             for name, value in row.items()} for row in rows
        ]}

    source_rows, _, _ = await read('SELECT "Started", "Occurred", "Sales" FROM "modely" ORDER BY "Sales"')

    async def preview(*, expand_level, sample_size, parent_key, **_):
        members = {}
        for row in source_rows:
            if row["Sales"] == excluded or (expand_level and row["Started"] != parent_key):
                continue
            key = row[columns_by_level[expand_level]]
            members[key.isoformat()] = str(key)
        return {"members": [
            {"level_name": columns_by_level[expand_level], "value": value, "value_type": "timestamp",
             "value_present": True, "caption": caption, "member_ordinal": ordinal}
            for ordinal, (value, caption) in enumerate(members.items())
        ][:sample_size]}

    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", preview)
    late = source_rows[-1]
    root_key = escape_member_key(late["Started"])
    leaf_key = escape_member_key(late["Occurred"])
    canonical = canonical_member_uname(
        hierarchy, "Occurred", [late["Started"], late["Occurred"]], is_multi_level=True,
    )
    root = canonical_member_uname(hierarchy, "Started", [late["Started"]], is_multi_level=True)

    async def discover(reference):
        method = ET.fromstring(f"""<Discover>
          <RequestType>MDSCHEMA_MEMBERS</RequestType>
          <Restrictions><RestrictionList>
            <MEMBER_UNIQUE_NAME>{escape(reference)}</MEMBER_UNIQUE_NAME>
            <TREE_OP>8</TREE_OP>
          </RestrictionList></Restrictions>
          <Properties><PropertyList><Catalog>{CUBE}</Catalog></PropertyList></Properties>
        </Discover>""")
        return await xmla_server._handle_discover(method, "demo", f"visible-{excluded}")

    for reference, hidden_sale in (
        (f"{hierarchy}.[Occurred].&[{late['Started']}]&[{leaf_key}]", 11),
        (f"{hierarchy}.[Occurred].&[{root_key}]&[{late['Occurred']}]", 29),
    ):
        for excluded in (0, hidden_sale):
            body, _ = await _execute(
                f"SELECT {{[Measures].[Sales]}} ON 0 FROM [{CUBE}] WHERE ({reference})",
                monkeypatch, query=query, **scope,
            )
            response = await discover(reference)
            rowset = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
            rows = list(ET.fromstring(response.body).iter(f"{rowset}row"))
            if excluded == 0:
                assert "Fault" in body and "typed unique name" in body, body
                assert b"Fault" in response.body and b"typed unique name" in response.body, response.body
                assert not rows
                continue
            assert "Fault" not in body and float(_cells(body)[0][1]) == 53, body
            assert response.status_code == 200, response.body
            row, = rows
            assert row.findtext(f"{rowset}MEMBER_UNIQUE_NAME") == canonical
            assert row.findtext(f"{rowset}PARENT_UNIQUE_NAME") == root
            assert row.findtext(f"{rowset}MEMBER_CAPTION") == str(late["Occurred"])
            assert row.findtext(f"{rowset}MEMBER_ORDINAL") == str(int(hidden_sale == 11))


@pytest.mark.asyncio
async def test_spark_member_result_limits_count_non_temporal_values_once(spark_connection):
    from shared.source_executor import SourceResultTooLargeError, execute_routed_query

    async def read(sql, *, max_rows=1):
        return await execute_routed_query(
            spark_connection, sql, member_timestamp_identity=True, max_rows=max_rows, max_bytes=256,
        )

    rows, _, columns = await read("SELECT repeat('x', 240) AS label")
    assert columns == ["label"]
    assert rows == [{"label": "x" * 240}]
    with pytest.raises(SourceResultTooLargeError, match="256 bytes"):
        await read("SELECT repeat('x', 241) AS label")
    with pytest.raises(SourceResultTooLargeError, match="1 rows"):
        await read("SELECT id FROM range(2)")

    rows, _, columns = await read("""
        SELECT repeat('x', 105) AS label,
               TIMESTAMP '2026-11-01T06:30:00.123456Z' AS label,
               TIMESTAMP_NTZ '2026-11-01 01:30:00.123456' AS local,
               CAST(NULL AS TIMESTAMP) AS missing
    """)
    first, second, local, missing = columns
    assert first != second
    assert rows == [{
        first: "x" * 105,
        second: datetime(2026, 11, 1, 6, 30, 0, 123456, tzinfo=UTC),
        local: datetime(2026, 11, 1, 1, 30, 0, 123456),
        missing: None,
    }]


@pytest.mark.asyncio
async def test_subselect_refuses_an_unresolved_conditional_set(monkeypatch):
    # Typed tokens need no member lookup, so nothing may run before the refusal.
    ae, de = (f"{H}.&[{encode_member_key_token(key, force_typed=True)}]" for key in ("AE", "DE"))
    body, sqls = await _execute(
        "SELECT {[Measures].[base_amount]} ON 0 FROM "
        f"(SELECT Distinct(Iif(1=1, {{{ae}}}, {{{de}}})) ON 0 FROM [{CUBE}])",
        monkeypatch,
    )
    assert "The IIF() set in this subselect could not be resolved" in body
    assert sqls == []


# --------------------------------------------------------------------------
# Excel's slicer statement, end to end
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_slicer_lists_every_member_and_marks_the_ones_with_data(monkeypatch):
    body, sqls = await _execute(slicer_statement(), monkeypatch)
    assert "Fault" not in body, body

    assert _axis_members(body, "Axis0") == ["[Measures].[__XLRelated]"]
    rows = _axis_members(body, "Axis1")
    assert sorted(rows) == sorted(flat_member_name(H, c) for c in ("AE", "DE", "EG", "FR"))
    related = {
        rows[ordinal]: value for ordinal, value in _cells(body).items()
    }
    # base_amount has a value for AE and DE only.
    assert related == {
        flat_member_name(H, "AE"): ("xsd:int", "1"),
        flat_member_name(H, "DE"): ("xsd:int", "1"),
        flat_member_name(H, "EG"): ("xsd:int", "0"),
        flat_member_name(H, "FR"): ("xsd:int", "0"),
    }
    # NonEmpty read exactly the measure the statement names.
    assert _measures_read(sqls) == {"base_amount"}
    # Bug-17573: the members of the level are read together. A query for each
    # tile made a date slicer of 1,021 members take over ten minutes.
    assert not [sql for sql in sqls if re.search(r'"country"\s*=', sql)], sqls


@pytest.mark.asyncio
async def test_slicer_has_data_follows_the_measures_the_statement_names(monkeypatch):
    """Two measures in the slice: a member with a value for either has data."""
    body, sqls = await _execute(
        slicer_statement("{ [Measures].[base_amount], [Measures].[fee_amount] }"),
        monkeypatch,
    )
    assert "Fault" not in body, body
    rows = _axis_members(body, "Axis1")
    related = {rows[o]: v[1] for o, v in _cells(body).items()}
    assert related == {
        flat_member_name(H, "AE"): "1", flat_member_name(H, "DE"): "1", flat_member_name(H, "EG"): "1", flat_member_name(H, "FR"): "0",
    }
    assert _measures_read(sqls) == {"base_amount", "fee_amount"}


@pytest.mark.asyncio
async def test_slicer_beside_a_selection_marks_data_under_that_selection(monkeypatch):
    """The statement Excel sends for a slicer when another one exists: the
    other selection and the measure arrive as CrossJoin(__XLSlice0, __XLSlice1)."""
    statement = slicer_statement().replace(
        " set __XLSlice0 as { [Measures].[base_amount] }\r\n",
        f" set __XLSlice0 as {{ {H}.&[AE], {H}.&[EG] }}\r\n"
        " set __XLSlice1 as { [Measures].[base_amount] }\r\n",
    ).replace(
        f"{LEVEL}.members,\r\n__XLSlice0)",
        f"{LEVEL}.members,\r\nCrossJoin(__XLSlice0,\r\n__XLSlice1)\r\n)",
    )
    assert "CrossJoin" in statement and "__XLSlice1" in statement
    body, sqls = await _execute(statement, monkeypatch)
    assert "Fault" not in body, body
    rows = _axis_members(body, "Axis1")
    related = {rows[o]: v[1] for o, v in _cells(body).items()}
    # Of the selected AE and EG only AE has a base_amount; every member is listed.
    assert related == {
        flat_member_name(H, "AE"): "1", flat_member_name(H, "DE"): "0", flat_member_name(H, "EG"): "0", flat_member_name(H, "FR"): "0",
    }
    assert _measures_read(sqls) == {"base_amount"}


@pytest.mark.asyncio
@pytest.mark.parametrize("measures", [_MEASURES, list(reversed(_MEASURES))])
async def test_non_empty_without_a_measure_is_the_members_that_exist(
    monkeypatch, measures,
):
    """Bug-10965: no measure is chosen for the user. NonEmpty(<set>) with no
    measure is the governed member list of the set, whatever the order of the
    measures in the model; FR and EG, which have no base_amount, are members
    all the same."""
    body, sqls = await _execute(
        f"WITH SET s AS NonEmpty({LEVEL}.members) "
        f"SELECT s ON 0 FROM [{CUBE}]",
        monkeypatch, measures=measures,
    )
    assert "Fault" not in body, body
    assert _axis_members(body, "Axis0") == [
        flat_member_name(H, "AE"), flat_member_name(H, "DE"),
        flat_member_name(H, "EG"), flat_member_name(H, "FR"),
    ]
    assert _measures_read(sqls) == set()


@pytest.mark.asyncio
async def test_non_empty_over_a_selection_and_no_measure_reads_no_measure(
    monkeypatch,
):
    """With a selection and no measure it is the members that exist under
    that selection (the member request this gateway already answers for a
    field under a filter); no measure is read."""
    body, sqls = await _execute(
        f"WITH SET s AS NonEmpty({LEVEL}.members, {{{H}.&[AE], {H}.&[EG]}}) "
        f"SELECT s ON 0 FROM [{CUBE}]",
        monkeypatch,
    )
    assert "Fault" not in body, body
    assert _axis_members(body, "Axis0") == [flat_member_name(H, "AE"), flat_member_name(H, "EG")]
    assert _measures_read(sqls) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("measures", [_MEASURES, list(reversed(_MEASURES))])
@pytest.mark.parametrize("statement", [
    f"SELECT FROM [{CUBE}]",
    f"SELECT FROM [{CUBE}] WHERE ({H}.&[AE])",
    f"SELECT {{{H}.[All]}} ON 0 FROM [{CUBE}]",
])
async def test_statement_that_names_no_measure_reads_no_measure(
    monkeypatch, measures, statement,
):
    """Bug-10965: a statement with no measure and no grouping asks the model
    for nothing. Its one cell is empty; it never holds a measure the gateway
    picked (it used to be the first measure, and before that every measure)."""
    body, sqls = await _execute(statement, monkeypatch, measures=measures)
    assert "Fault" not in body, body
    assert sqls == []
    assert _cells(body) == {}
    assert "[Measures]" not in body.split("<Axes>", 1)[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("measures", [_MEASURES, list(reversed(_MEASURES))])
async def test_member_list_with_no_measure_is_complete(monkeypatch, measures):
    """What Excel sends for a field on Rows with nothing in Values: every
    member of the field, and no measure decides which are listed."""
    body, sqls = await _execute(
        f"SELECT NON EMPTY Hierarchize(AddCalculatedMembers({{{LEVEL}.members}})) "
        f"DIMENSION PROPERTIES PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME ON COLUMNS "
        f"FROM [{CUBE}] CELL PROPERTIES VALUE, FORMAT_STRING",
        monkeypatch, measures=measures,
    )
    assert "Fault" not in body, body
    assert _axis_members(body, "Axis0") == [
        flat_member_name(H, "AE"), flat_member_name(H, "DE"),
        flat_member_name(H, "EG"), flat_member_name(H, "FR"),
    ]
    assert _measures_read(sqls) == set()
    assert _cells(body) == {}


@pytest.mark.asyncio
async def test_an_undeclared_set_name_is_refused_not_run_as_a_query(monkeypatch):
    body, sqls = await _execute(
        f"WITH SET a AS SubSet(b, 0, 10) SELECT a ON 0 FROM [{CUBE}]",
        monkeypatch,
    )
    assert "The set b is not defined in this statement or in the model." in body
    assert sqls == []


@pytest.mark.asyncio
async def test_a_period_measure_named_by_the_statement_keeps_every_tile(
    monkeypatch,
):
    """The statement asked for a period figure and holds no period. The
    figure's cells report why (Bug-10966) and a cell that reports a reason is
    not an empty cell, so every member is listed as a member with something
    to show. No other measure is read in its place."""
    body, sqls = await _execute(
        slicer_statement("{ [Measures].[Total ytd] }"), monkeypatch,
    )
    assert "Fault" not in body, body
    rows = _axis_members(body, "Axis1")
    assert sorted(rows) == sorted(flat_member_name(H, c) for c in ("AE", "DE", "EG", "FR"))
    assert {v[1] for v in _cells(body).values()} == {"1"}
    assert _measures_read(sqls) == {"Total ytd"}


# --------------------------------------------------------------------------
# Discover: no default measure
# --------------------------------------------------------------------------

@pytest.mark.parametrize("measures", [_MEASURES, list(reversed(_MEASURES)), []])
def test_discover_advertises_no_default_measure(measures):
    """Bug-10965: the cube has no default measure, so none is advertised --
    in particular not one picked by the order of the model's measures."""
    from src.dax.mdschema import _rows_hierarchies

    rows = _rows_hierarchies(CUBE, [], measures)
    measures_row = next(r for r in rows if r["HIERARCHY_UNIQUE_NAME"] == "[Measures]")
    assert measures_row["DEFAULT_MEMBER"] == ""


# --------------------------------------------------------------------------
# The set algebra, over member lists the governed evaluation returns
# --------------------------------------------------------------------------

_LEVEL_MEMBERS = [f"[d].[h].[{c}]" for c in "abcde"]


async def _resolve(statement: str, non_empty_members=("[d].[h].[b]", "[d].[h].[d]")):
    asked: list[tuple] = []

    async def evaluate(expr, exclude_empty):
        asked.append(("set", expr))
        if expr.replace(" ", "").casefold() == "[d].[h].[l].members":
            return list(_LEVEL_MEMBERS)
        raise ValueError(f"unexpected set {expr}")

    async def non_empty(expr, measures, coordinate):
        asked.append(("nonempty", expr, tuple(measures), coordinate))
        return list(non_empty_members)

    return await resolve_statement_sets(statement, evaluate, non_empty), asked


@pytest.mark.asyncio
async def test_sets_are_written_out_and_their_declarations_removed():
    out, asked = await _resolve(
        "WITH SET has AS NonEmpty([d].[h].[l].members, {[Measures].[m]}) "
        "SET rest AS Except([d].[h].[l].members, has) "
        "SET both AS Union(has, rest) "
        "SELECT both ON 0 FROM [c]"
    )
    assert out.split() == (
        "SELECT {[d].[h].[b], [d].[h].[d], [d].[h].[a], [d].[h].[c], [d].[h].[e]} "
        "ON 0 FROM [c]"
    ).split()
    assert not has_statement_sets(out)
    # NonEmpty was asked once, for the measure written in the statement.
    assert [a for a in asked if a[0] == "nonempty"] == [
        ("nonempty", "[d].[h].[l].members", ("[Measures].[m]",), ()),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("expression, expected", [
    ("Intersect([d].[h].[l].members, {[d].[h].&[c], [d].[h].&[z]})", ["c"]),
    ("Except([d].[h].[l].members, {[d].[h].[a], [d].[h].[b]})", ["c", "d", "e"]),
    ("Union({[d].[h].[a]}, {[d].[h].[a], [d].[h].[b]})", ["a", "b"]),
    ("Union({[d].[h].[a]}, {[d].[h].[a]}, ALL)", ["a", "a"]),
    ("SubSet([d].[h].[l].members, 1, 2)", ["b", "c"]),
    ("SubSet([d].[h].[l].members, 3)", ["d", "e"]),
    ("Head([d].[h].[l].members, 2)", ["a", "b"]),
    ("Tail([d].[h].[l].members)", ["e"]),
    ("Iif([d].[h].[l].members.Count = 5, {[d].[h].[a]}, {})", ["a"]),
    ("Iif(Count({[d].[h].[a]}) > 1, {[d].[h].[a]}, {})", []),
    # Excel's start position: never negative.
    ("SubSet([d].[h].[l].members, iif(0 - 2 < 0, 0, 0 - 2), 1 + 1)", ["a", "b"]),
])
async def test_set_functions_over_member_lists(expression, expected):
    out, _asked = await _resolve(
        f"WITH SET s AS {expression} SELECT s ON 0 FROM [c]"
    )
    written = re.search(r"SELECT \{(.*?)\} ON 0", out).group(1)
    names = re.findall(r"\[([a-z])\](?=,|$)", written.replace(" ", ""))
    assert names == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("operator, qualifier, expected_country", [
    ("Intersect", "Country Code", "AE"),
    ("Except", "Country Code", "DE"),
    ("Intersect", "Market", "AE"),
])
async def test_statement_sets_recognize_flat_level_qualifiers(monkeypatch, operator, qualifier, expected_country):
    """Bug-15641: publish the declared level and accept the saved qualifier."""
    hierarchy = "[Hierarchies].[Market]"
    level = f"{hierarchy}.[{qualifier}]"
    dimensions = [{**_DIMENSIONS[0], "source_column_id": "country_column"}]
    hierarchies = [{
        "id": "market", "name": "Market",
        "levels": [{"name": "Country Code", "key_attribute": {"id": "country_column"}}],
    }]
    body, _ = await _execute(
        f"WITH SET Selected AS {operator}("
        f"{{{hierarchy}.[AE], {hierarchy}.[DE]}}, {{{level}.&[AE]}}) "
        "SELECT { [Measures].[base_amount] } ON 0, Selected ON 1 "
        f"FROM [{CUBE}]",
        monkeypatch,
        dimensions=dimensions, hierarchies=hierarchies,
    )
    assert "Fault" not in body, body
    assert _axis_members(body, "Axis1") == [flat_member_name(hierarchy, expected_country)], body
    from src.dax.cube_model import build_cube_dimensions
    from src.dax.mdschema import _rows_levels

    row = next(row for row in _rows_levels(CUBE, build_cube_dimensions(dimensions, hierarchies), {})
               if row["HIERARCHY_UNIQUE_NAME"] == hierarchy and row["LEVEL_NUMBER"] == "1")
    assert f"<LName>{row['LEVEL_UNIQUE_NAME']}</LName>" in body
    assert _cells(body)[0][1] == {"AE": "10.0", "DE": "20.0"}[expected_country]


@pytest.mark.asyncio
@pytest.mark.parametrize("left, right", [
    ("[d].[h].&[ABC]", "[d].[h].&[abc]"),
    (f"[d].[h].&[{escape_member_key(1)}]", "[d].[h].&[1]"),
    (f"[d].[h].&[{escape_member_key(None)}]", "[d].[h].&[None]"),
    ("([d].[h].[New York], [Measures].[m])", "([d].[h].[NewYork], [Measures].[m])"),
    ("[d].[h].[Team].&[A]", "[d].[h].[Division].&[A]"),
    ("[d].[h].[Team].&[West]&[A]", "[d].[h].[Team].&[East]&[A]"),
])
async def test_union_keeps_distinct_member_coordinates(left, right):
    """Bug-13454."""
    out, _asked = await _resolve(f"WITH SET s AS Union({{{left}}}, {{{right}}}) SELECT s ON 0 FROM [c]")
    assert out.strip() == f"SELECT {{{left}, {right}}} ON 0 FROM [c]"


@pytest.mark.asyncio
async def test_non_empty_reads_the_other_selections_as_filters():
    """A second slicer: Excel writes the first slicer's selection and the
    measure as a cross join. All members restrict nothing."""
    statement = (
        "WITH SET s0 AS {{ {sel} }} SET s1 AS {{ [Measures].[m], [Measures].[n] }} "
        "SET has AS NonEmpty([d].[h].[l].members, CrossJoin(s0, s1)) "
        "SELECT has ON 0 FROM [c]"
    )
    _out, asked = await _resolve(statement.format(sel="[e].[g].[All]"))
    assert asked == [
        ("nonempty", "[d].[h].[l].members", ("[Measures].[m]", "[Measures].[n]"), ()),
    ]
    _out, asked = await _resolve(
        statement.format(sel="[e].[g].&[x], [e].[g].&[y]")
    )
    candidates = ", ".join(_LEVEL_MEMBERS)
    assert asked == [
        ("set", "[d].[h].[l].members"),
        ("nonempty", candidates, ("[Measures].[m]", "[Measures].[n]"), (("[e].[g].&[x]", "[e].[g].&[y]"),)),
    ]
    # A selection with no measure beside it: no measure is asked for.
    _out, asked = await _resolve(
        "WITH SET has AS NonEmpty([d].[h].[l].members, {[e].[g].&[x]}) "
        "SELECT has ON 0 FROM [c]"
    )
    assert asked == [
        ("set", "[d].[h].[l].members"),
        ("nonempty", candidates, (), (("[e].[g].&[x]",),)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("second, selections", [
    ("{[e].[g].[All], [e].[g].&[x], [e].[g].&[y]}", [(), (("[e].[g].&[x]", "[e].[g].&[y]"),)]),
    ("{[e].[g].[One].&[x], [e].[g].[One].&[y], [e].[g].[Two].&[x]&[z]}",
     [(("[e].[g].[One].&[x]", "[e].[g].[One].&[y]"),), (("[e].[g].[Two].&[x]&[z]",),)]),
    ("{[d].[h].[a], [d].[h].[b]}", [(("[d].[h].[a]",),), (("[d].[h].[b]",),)]),
    ("CrossJoin({[e].[g].&[x], [e].[g].&[y]}, {[f].[f].&[1], [f].[f].&[2]})",
     [(("[e].[g].&[x]", "[e].[g].&[y]"), ("[f].[f].&[1]", "[f].[f].&[2]"))]),
], ids=["total-beside-members", "two-levels", "field-of-the-set", "two-fields"])
async def test_non_empty_checks_one_level_of_a_selection_together(second, selections):
    """Bug-19696: a check for each shape of the second set, not for each member."""
    _out, asked = await _resolve(
        f"WITH SET has AS NonEmpty([d].[h].[l].members, {second}) SELECT has ON 0 FROM [c]"
    )
    assert [a[3] for a in asked if a[0] == "nonempty"] == selections


@pytest.mark.asyncio
async def test_non_empty_refuses_a_non_product_of_distinct_members():
    """Bug-13454."""
    with pytest.raises(ValueError, match="cross join"):
        await _resolve(
            "WITH SET s AS NonEmpty([d].[h].[l].members, "
            "{([a].[a].[ABC], [b].[b].[X]), ([a].[a].[abc], [b].[b].[Y])}) "
            "SELECT s ON 0 FROM [c]"
        )


@pytest.mark.asyncio
async def test_a_bracketed_set_name_and_an_unused_set():
    """``[s]`` and ``s`` are one set; a set nothing refers to is not evaluated
    (Excel's Timeline statement keeps one in its second request)."""
    out, asked = await _resolve(
        "WITH SET [My Set] AS Head([d].[h].[l].members, 1) "
        "SET unused AS NonEmpty([d].[h].[l].members, [Measures].[not here]) "
        "SELECT [My Set] ON 0 FROM [c]"
    )
    assert out.split() == "SELECT {[d].[h].[a]} ON 0 FROM [c]".split()
    assert [a[0] for a in asked] == ["set"]


@pytest.mark.asyncio
async def test_a_set_defined_in_terms_of_itself_is_refused():
    with pytest.raises(ValueError, match="in terms of itself"):
        await _resolve(
            "WITH SET a AS Union(b, {[d].[h].[a]}) SET b AS Head(a, 1) "
            "SELECT a ON 0 FROM [c]"
        )


@pytest.mark.asyncio
async def test_set_sizes_reach_a_calculated_member_as_written_members():
    out, _asked = await _resolve(
        "WITH SET s AS Head([d].[h].[l].members, 2) "
        "MEMBER [Measures].[n] AS s.Count "
        "SELECT {[Measures].[n]} ON 0 FROM [c]"
    )
    assert "MEMBER [Measures].[n] AS {[d].[h].[a], [d].[h].[b]}.Count" in out
    assert "SET s" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("statement, message", [
    # Not a full cross product of the selections and the measures.
    ("WITH SET s AS NonEmpty([d].[h].[l].members, {([e].[g].[x], [Measures].[m]), "
     "([e].[g].[y], [Measures].[n])}) SELECT s ON 0 FROM [c]",
     "cross join of measures and member sets"),
    ("WITH SET s AS SubSet([d].[h].[l].members, [Measures].[m]) "
     "SELECT s ON 0 FROM [c]", "is not a number"),
    ("WITH SET s AS Union([d].[h].[l].members) SELECT s ON 0 FROM [c]",
     "needs two sets"),
])
async def test_what_cannot_be_evaluated_is_refused(statement, message):
    with pytest.raises(ValueError, match=message):
        await _resolve(statement)


# --------------------------------------------------------------------------
# Intersect(<H>.CurrentMember, <set>).Count
# --------------------------------------------------------------------------

def test_member_test_is_recognised_in_either_argument_order():
    for body in (
        "Intersect([d].[h].CurrentMember, {[d].[h].[a]}).Count",
        "Intersect({[d].[h].[a]}, [d].[h].currentmember).Count",
        "Count(Intersect([d].[h].CurrentMember, {[d].[h].[a]}))",
    ):
        (test,) = match_member_in_set(
            f"WITH MEMBER [Measures].[t] AS {body} "
            "SELECT {[Measures].[t]} ON 0, {[d].[h].[a]} ON 1 FROM [c]"
        )
        assert (test.measure, test.hierarchy) == ("[Measures].[t]", "[d].[h]")
    # A count of a set that does not test the current member is not one.
    assert match_member_in_set(
        "WITH MEMBER [Measures].[t] AS Intersect({[d].[h].[a]}, {[d].[h].[b]}).Count "
        "SELECT {[Measures].[t]} ON 0 FROM [c]"
    ) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("selected, expected_fault", [
    (f"{LEVEL}.&[DE], {LEVEL}.&[EG]", False),
    (f"{H}.[DE], {LEVEL}.&[EG]", False),
    (f"{H}.[missing]", True),
])
async def test_member_test_leaves_other_measures_as_the_governed_answer(
    monkeypatch, selected, expected_fault,
):
    body, sqls = await _execute(
        f"WITH MEMBER [Measures].[t] AS Count(Intersect({H}.CurrentMember, {{{selected}}})) "
        "SELECT {[Measures].[base_amount], [Measures].[t]} ON 0, "
        f"{{{LEVEL}.members}} ON 1 FROM [{CUBE}]",
        monkeypatch,
    )
    if expected_fault:
        assert "Fault" in body and "could not be resolved" in body
        return
    assert "Fault" not in body, body
    rows = _axis_members(body, "Axis1")
    cells = _cells(body)
    by_row = {
        rows[i]: (cells.get(i * 2, (None, None))[1], cells[i * 2 + 1])
        for i in range(len(rows))
    }
    assert by_row == {
        flat_member_name(H, "AE"): ("10.0", ("xsd:int", "0")),
        flat_member_name(H, "DE"): ("20.0", ("xsd:int", "1")),
        flat_member_name(H, "EG"): (None, ("xsd:int", "1")),
        flat_member_name(H, "FR"): (None, ("xsd:int", "0")),
    }
    assert _measures_read(sqls) == {"base_amount"}


# --------------------------------------------------------------------------
# A hierarchy slicer: where each tile sits (Generate over Ascendants)
# --------------------------------------------------------------------------

_PATH = (
    f"Generate( \r\n\tAscendants({H}.currentmember), \r\n"
    f"\t\t\t\t{H}.currentmember.unique_name, \r\n\t\t\t\t\"__XLPSEP\") "
)


def test_ancestor_path_measure_is_recognised():
    (path,) = match_member_in_set(
        f"WITH MEMBER [Measures].[__XLPath] AS {_PATH} "
        f"SELECT {{[Measures].[__XLPath]}} ON 0, {{{H}.&[AE]}} ON 1 FROM [c]"
    )
    assert (path.hierarchy, path.separator) == (H, "__XLPSEP")
    # The name must be the same hierarchy's current member.
    assert match_member_in_set(
        "WITH MEMBER [Measures].[p] AS Generate(Ascendants([d].[h].CurrentMember), "
        "[d].[other].CurrentMember.Unique_Name, \"-\") "
        "SELECT {[Measures].[p]} ON 0 FROM [c]"
    ) == []


@pytest.mark.asyncio
async def test_hierarchy_slicer_statement_returns_the_path_and_the_data_mark(
    monkeypatch,
):
    """The second statement Excel sends for a slicer on a hierarchy (real
    Excel, 2026-10-08): the path of each tile and whether it has data."""
    body, sqls = await _execute(
        "with\r\n \r\nmember [Measures].[__XLRelated] as "
        f"Intersect( {H}.currentmember, {{{LEVEL}.&[AE], {LEVEL}.&[DE]}} ).Count\r\n"
        f" \r\nmember [Measures].[__XLPath] as \r\n{_PATH}\r\n\r\n"
        "select { [Measures].[__XLPath], [Measures].[__XLRelated] } on 0, \r\n"
        f"{{{LEVEL}.&[AE], {LEVEL}.&[DE], {LEVEL}.&[EG], {LEVEL}.&[FR]}} on 1 \r\n"
        f"from [{CUBE}] \r\ncell properties value",
        monkeypatch,
    )
    assert "Fault" not in body, body
    assert _axis_members(body, "Axis0") == [
        "[Measures].[__XLPath]", "[Measures].[__XLRelated]",
    ]
    rows = _axis_members(body, "Axis1")
    cells = _cells(body)
    by_row = {rows[i]: (cells[i * 2], cells[i * 2 + 1]) for i in range(len(rows))}
    assert by_row == {
        flat_member_name(H, c): (
            ("xsd:string", f"{flat_member_name(H, c)}__XLPSEP{H}.[All]"),
            ("xsd:int", "1" if c in ("AE", "DE") else "0"),
        )
        for c in ("AE", "DE", "EG", "FR")
    }
    # Asking for the All member alone reads no measure at all (Bug-10965).
    assert _measures_read(sqls) == set()


_GEO = "[Hierarchies].[Geo]"
_DAY = "[Dimensions].[day]"


def _written_members(shape: str, count: int) -> tuple[str, list[str]]:
    """``count`` members, two for each parent, in the spelling ``shape`` names."""
    if shape == "date field":
        days = [date(2024, 1, 1) + timedelta(days=i) for i in range(count)]
        return _DAY, [f"{_DAY}.&[{encode_member_key_token(day)}]" for day in days]
    paths = [
        (2000 + i // 2, i) if shape == "numbered level" else (f"C{i // 2}", f"C{i // 2}T{i}")
        for i in range(count)
    ]
    spell = (
        (lambda key: encode_member_key_token(key, force_typed=True))
        if shape == "typed level" else str
    )
    return _GEO, [f"{_GEO}.[City].&[{spell(a)}]&[{spell(b)}]" for a, b in paths]


@pytest.mark.asyncio
@pytest.mark.parametrize("use", ["slicer tiles", "report filter", "where", "member property"])
@pytest.mark.parametrize("shape", ["date field", "typed level", "text level", "numbered level"])
async def test_reads_do_not_grow_with_the_members_a_statement_names(monkeypatch, shape, use):
    """Bug-17573: the members one statement names are read together.

    A query for each member, or for each parent, froze Excel on a long list.
    So did reading the long list itself once for every reader of the statement,
    and comparing each member with every other one.
    """
    parsed: Counter[str] = Counter()
    compared = 0
    parse, identify = ts_mdx_parser._parse_mdx_expression, mdx_slicer_filters.member_key_identity

    def counted_parse(text):
        parsed[text] += 1
        return parse(text)

    def counted_identity(value):
        nonlocal compared
        compared += 1
        return identify(value)

    monkeypatch.setattr(ts_mdx_parser, "_parse_mdx_expression", counted_parse)
    monkeypatch.setattr(mdx_slicer_filters, "member_key_identity", counted_identity)

    async def reads(count: int) -> int:
        nonlocal compared
        parsed.clear()
        compared = 0
        hierarchy, members = _written_members(shape, count)
        listed = "{" + ", ".join(members) + "}"
        statement = {
            "slicer tiles": (
                f"with member [Measures].[__XLRelated] as Intersect({hierarchy}.currentmember, {listed}).Count "
                f"select {{[Measures].[__XLRelated]}} on 0, {listed} on 1 from [{CUBE}]"
            ),
            "report filter": (
                f"select {{[Measures].[base_amount]}} on 0 from (select {listed} on 0 from [{CUBE}])"
            ),
            "where": f"select {{[Measures].[base_amount]}} on 0 from [{CUBE}] where ({listed})",
            "member property": "with " + " ".join(
                f"member [Measures].[P{i}] as 'strtomember(\"{name}\").UniqueName'"
                for i, name in enumerate(members)
            ) + f" select {{{', '.join(f'[Measures].[P{i}]' for i in range(count))}}} on 0 from [{CUBE}]",
        }[use]

        with sqlite3.connect(":memory:") as db:
            db.row_factory = sqlite3.Row
            kind = "INTEGER" if shape == "numbered level" else "TEXT"
            db.execute(f'CREATE TABLE {CUBE} ("Country" {kind}, "City" {kind}, day TEXT, base_amount REAL)')
            db.executemany(f"INSERT INTO {CUBE} VALUES (?, ?, ?, 1)", [
                (2000 + i // 2, i, str(date(2024, 1, 1) + timedelta(days=i)))
                if shape == "numbered level" else
                (f"C{i // 2}", f"C{i // 2}T{i}", str(date(2024, 1, 1) + timedelta(days=i)))
                for i in range(count)
            ])

            def query(sql):
                result = db.execute(sql)
                columns = [column[0] for column in result.description]
                rows = [dict(row) for row in result.fetchall()]
                for row in rows:
                    if row.get("day"):
                        row["day"] = date.fromisoformat(row["day"])
                return {"columns": columns, "rows": rows}

            body, sqls = await _execute(
                statement, monkeypatch, query=query,
                dimensions=[
                    {"id": "d1", "name": "country", "source_column_id": "c1"},
                    {"id": "d2", "name": "city", "source_column_id": "c2"},
                    {"id": "d3", "name": "day", "source_column_id": "c3", "data_type": "date"},
                ],
                hierarchies=[{
                    "id": "geo", "name": "Geo",
                    "xmla_dimension_unique_name": "[Hierarchies]",
                    "xmla_hierarchy_unique_name": _GEO,
                    "levels": [
                        {"ordinal": i, "name": name, "key_attribute": {"id": dim, "source": "physical_column"}}
                        for i, (name, dim) in enumerate((("Country", "d1"), ("City", "d2")))
                    ],
                }],
            )
        assert "Fault" not in body, body
        if use == "slicer tiles":
            assert [value for _type, value in _cells(body).values()] == ["1"] * count
        elif use == "member property":
            assert len(_cells(body)) == count
        else:
            assert float(_cells(body)[0][1]) == count
        assert not [text for text, times in parsed.items() if times > 1 and len(text) > 1024]
        assert compared <= 12 * count
        return len(sqls)

    few, many = await reads(4), await reads(24)
    assert many == few <= 4
