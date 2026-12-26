import json
from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest

from shared.connector_qualify import quote_identifier
from shared.typed_member_ref import (
    JSON_NULL_MEMBER, decode_member_key_token, encode_member_key_token,
)
from src.dax import xmla_server
from src.dax.mdx_execute import _build_flat_column_positions, _build_subtotal_cell_data
from src.dax.session_cubes import BoundSessionCube
from src.dax.xmla_server import (
    _correlated_filter_sql, _prepare_session_cube_query,
    _topn_member_predicate, _where_literal,
)
from src.dax.member_uname import (
    escape_member_key, qualify_member_uname, unescape_member_key,
)


def _quote(name):
    return quote_identifier("postgresql", name)


@pytest.mark.asyncio
async def test_real_group_member_predicate_preserves_boolean_and_jsonb_types(monkeypatch):
    monkeypatch.setattr(xmla_server, "_subtotal_grain_budget", lambda: 8)
    monkeypatch.setattr(xmla_server, "_member_page_limit", lambda: 20)
    monkeypatch.setattr(xmla_server, "system_snapshot_get", lambda _key: "Other")
    dimensions = [
        {"name": "flag", "data_type": "BOOLEAN"},
        {"name": "payload", "data_type": "JSONB"},
    ]
    query = _prepare_session_cube_query(
        BoundSessionCube("view", [], [], []), dimensions, [], "model",
    )
    boolean_filter = query.member_predicate([[ ("flag", True) ], [("flag", False) ]])
    json_filter = query.member_predicate([
        [("payload", {"flag": True})], [("payload", {"flag": 1})],
    ])
    captured = []
    async def source_executor(**kwargs):
        captured.append(kwargs["sql"])
        return {"columns": [], "rows": []}
    await query._source(source_executor, sql=f"SELECT 1 WHERE {boolean_filter}")
    await query._source(source_executor, sql=f"SELECT 1 WHERE {json_filter}")
    assert "TRUE" in captured[0] and "FALSE" in captured[0]
    assert "'TRUE'" not in captured[0] and "'FALSE'" not in captured[0]
    assert """'{"flag":true}'""" in captured[1] and "AS JSONB" in captured[1]
    assert """'{"flag":1}'""" in captured[1] and "AS JSONB" in captured[1]
    assert len(captured) == 2


def test_topn_predicate_deduplicates_by_typed_identity_and_keeps_raw_values():
    rows = [
        {"payload": {"flag": True}}, {"payload": {"flag": 1}},
        {"payload": {"flag": True}}, {"payload": [True]}, {"payload": [1]},
    ]
    predicate = _topn_member_predicate(
        detail_rows=rows, grain_dim_cols=["payload"], quote_fn=_quote,
        dim_type_map={"payload": "JSONB"},
    )
    assert predicate is not None
    assert predicate.count("""'{"flag":true}'::jsonb""") == 1
    assert predicate.count("""'{"flag":1}'::jsonb""") == 1
    assert predicate.count("""'[true]'::jsonb""") == 1
    assert predicate.count("""'[1]'::jsonb""") == 1


def test_topn_predicate_does_not_collapse_boolean_and_integer_rows():
    predicate = _topn_member_predicate(
        detail_rows=[{"key": True}, {"key": 1}, {"key": True}],
        grain_dim_cols=["key"], quote_fn=_quote,
    )
    assert predicate == '"key" IN (TRUE, 1)'


def test_structured_flat_column_subtotal_coordinates_keep_exact_ordinals():
    col_members = [
        {"hierarchy": "[payload].[payload]", "key": {"flag": True}, "caption": "same"},
        {"hierarchy": "[payload].[payload]", "key": {"flag": 1}, "caption": "same"},
    ]
    axis_tuples, flat_dims, positions = _build_flat_column_positions(
        ["[payload].[payload]"], col_members, ["Amount"], "Amount",
    )
    assert axis_tuples is None
    rows = [
        {"payload": {"flag": True}, "Amount": 10},
        {"payload": {"flag": 1}, "Amount": 20},
    ]
    xml = _build_subtotal_cell_data(
        rows, col_members, ["Amount"], "Amount",
        col_positions=positions, col_flat_dims=flat_dims,
    )
    import re
    cells = re.findall(r'<Cell CellOrdinal="(\d+)"><Value[^>]*>([^<]+)</Value></Cell>', xml)
    assert cells == [("0", "10.0"), ("3", "20.0")]
    assert len({ordinal for ordinal, _value in cells}) == 2


def test_gateway_uname_codec_round_trips_native_decimal_and_temporal_keys():
    values = [
        Decimal("12345678901234567890.123456789012345678901"),
        date(2026, 10, 23),
        datetime.fromisoformat("2026-10-23T17:19:00.123456+01:00"),
        UUID("12345678-1234-5678-9012-123456789abc"),
        time(17, 19, 0, 123456),
        time.fromisoformat("17:19:00.123456+01:30"),
    ]
    for value in values:
        assert unescape_member_key(escape_member_key(value)) == value
        assert type(unescape_member_key(escape_member_key(value))) is type(value)


@pytest.mark.parametrize(
    ("value", "column_type"),
    [
        (Decimal("1.25"), "TEXT"),
        ({"x": 1}, "JSON"),
        (b"unsupported", "BYTEA"),
    ],
)
def test_gateway_predicate_literal_rejects_unsupported_typed_key_boundaries(value, column_type):
    with pytest.raises(TypeError, match="member key|member predicate"):
        _where_literal(value, column_type)




@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, "'true'::jsonb"), (False, "'false'::jsonb"),
        (1, "'1'::jsonb"), (0, "'0'::jsonb"),
        (Decimal("12345678901234567890.1200"), "'12345678901234567890.1200'::jsonb"),
        ("abc", r"""'"abc"'::jsonb"""),
        ({"x": 1}, r"""'{"x":1}'::jsonb"""),
        ([True], "'[true]'::jsonb"),
        (JSON_NULL_MEMBER, "'null'::jsonb"),
    ],
)
def test_g13_dr005_jsonb_member_literals_preserve_json_scalar_type(value, expected):
    assert _where_literal(value, "JSONB") == expected


def test_g13_dr005_jsonb_sql_null_remains_distinct_from_json_null_member():
    assert _where_literal(None, "JSONB") == "NULL"
    assert _where_literal(JSON_NULL_MEMBER, "JSONB") == "'null'::jsonb"
    token = encode_member_key_token(JSON_NULL_MEMBER)
    assert decode_member_key_token(token) is JSON_NULL_MEMBER


def test_g13_dr004_correlated_member_predicate_uses_is_null_for_sql_null():
    predicate = _correlated_filter_sql(
        {"any": [[("month", None)]]}, _quote, {"month": "INTEGER"},
    )
    assert predicate == '"month" IS NULL'


def test_g13_dr005_topn_predicate_keeps_json_null_and_sql_null_distinct():
    predicate = _topn_member_predicate(
        detail_rows=[{"payload": JSON_NULL_MEMBER}, {"payload": None}],
        grain_dim_cols=["payload"], quote_fn=_quote,
        dim_type_map={"payload": "JSONB"},
    )
    assert predicate == r"""("payload" IN ('null'::jsonb) OR "payload" IS NULL)"""

@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, "'true'::jsonb"), (False, "'false'::jsonb"),
        (1, "'1'::jsonb"), (0, "'0'::jsonb"),
        ("abc", r"""'"abc"'::jsonb"""),
        ({"x": 1}, r"""'{"x":1}'::jsonb"""),
        ([True], "'[true]'::jsonb"),
        (JSON_NULL_MEMBER, "'null'::jsonb"),
    ],
)
def test_g13_dr005_ordinary_session_member_predicate_uses_jsonb_literals(value, expected):
    query = _prepare_session_cube_query(
        BoundSessionCube("view", [], [], []),
        [{"name": "payload", "data_type": "JSONB"}], [], "model",
    )
    predicate = query.member_predicate([[("payload", value)]])
    parsed_literal = expected.removesuffix("::jsonb")
    assert predicate == f'"payload" = CAST({parsed_literal} AS JSONB)'


def test_g13_dr005_topn_survivors_encode_scalars_and_both_null_kinds():
    predicate = _topn_member_predicate(
        detail_rows=[
            {"payload": True}, {"payload": False}, {"payload": 1},
            {"payload": 0}, {"payload": "abc"}, {"payload": {"x": 1}},
            {"payload": [True]}, {"payload": JSON_NULL_MEMBER}, {"payload": None},
        ],
        grain_dim_cols=["payload"], quote_fn=_quote,
        dim_type_map={"payload": "JSONB"},
    )
    assert predicate == r"""("payload" IN ('true'::jsonb, 'false'::jsonb, '1'::jsonb, '0'::jsonb, '"abc"'::jsonb, '{"x":1}'::jsonb, '[true]'::jsonb, 'null'::jsonb) OR "payload" IS NULL)"""

def test_g13_dr003_composite_selection_round_trips_native_keys_without_losing_correlation():
    from src.dax.xmla_server import _CORRELATED_FILTER_KEY, _mdx_extract_where_filters

    levels = {
        "h": {
            "year": "year_key", "amount": "amount_key",
            "effective": "date_key", "payload": "payload_key",
        },
    }
    left = qualify_member_uname(
        "[D].[H]", "payload",
        [2025, Decimal("1.200"), date(2025, 1, 1), {"caption": "shared"}],
    )
    right = qualify_member_uname(
        "[D].[H]", "payload",
        [2026, Decimal("2.400"), date(2026, 1, 1), {"caption": "shared"}],
    )
    filters = _mdx_extract_where_filters(
        "{" + left + ", " + right + "}",
        {"year_key", "amount_key", "date_key", "payload_key"},
        hierarchy_level_dim_map=levels,
    )
    entries = [json.loads(item) for item in filters[_CORRELATED_FILTER_KEY]]
    assert len(entries) == 1
    predicate = _correlated_filter_sql(
        entries[0], _quote,
        {"year_key": "INTEGER", "amount_key": "NUMERIC", "date_key": "DATE", "payload_key": "JSONB"},
    )
    expected = r"""(("year_key" = 2025 AND "amount_key" = 1.200 AND "date_key" = '2025-01-01' AND "payload_key" = '{"caption":"shared"}'::jsonb) OR ("year_key" = 2026 AND "amount_key" = 2.400 AND "date_key" = '2026-01-01' AND "payload_key" = '{"caption":"shared"}'::jsonb))"""
    assert predicate == expected


def test_g13_dr001_synthetic_groups_reuse_typed_partition_lookup():
    from src.dax.mdx_calc_members import parse_calc_members, plan_aggregate_requeried
    from src.dax.ts_mdx_parser import parse_mdx

    parsed = parse_mdx(
        "WITH MEMBER [Region].[Region].[Bundle] AS "
        "Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]}) "
        "SELECT {[Measures].[Amount]} ON 0 FROM [demo]"
    )
    calcs = parse_calc_members(parsed.with_members)
    rows = [
        {"Region": "A", "Country": None, "Amount": 10},
        {"Region": "A", "Country": True, "Amount": 20},
        {"Region": "B", "Country": 1, "Amount": 30},
    ]
    specs = plan_aggregate_requeried(
        calcs, [{"name": "Amount", "default_agg": "avg"}],
        "demo", ["Region", "Country"], rows,
    )
    assert len(specs) == 3
    assert len({spec.partition_key for spec in specs}) == 3
    assert {tuple(spec.partition_values) for spec in specs} == {
        ("(blank)",), ("True",), ("1",),
    }
    assert {
        (type(spec.partition_raw_values[0]), spec.partition_raw_values[0])
        for spec in specs
    } == {(type(None), None), (bool, True), (int, 1)}
    from src.dax.mdx_calc_members import build_requery_sql

    bool_spec = next(
        spec for spec in specs
        if type(spec.partition_raw_values[0]) is bool and spec.partition_raw_values[0] is True
    )
    bool_spec.dim_types = {"Country": "BOOLEAN"}
    assert '"Country" = TRUE' in build_requery_sql(bool_spec)
    int_spec = next(
        spec for spec in specs
        if type(spec.partition_raw_values[0]) is int and spec.partition_raw_values[0] == 1
    )
    int_spec.dim_types = {"Country": "INTEGER"}
    assert '"Country" = 1' in build_requery_sql(int_spec)


def test_g13_dr002_requery_member_sets_use_typed_literals_and_null_semantics():
    from src.dax.mdx_calc_members import DenomReQuerySpec, build_denominator_requery_sql

    spec = DenomReQuerySpec(
        calc_name="BundleRatio", measure_name="Amount", agg="avg",
        model_slug="demo", partition_key=("all",),
        member_dim="payload",
        member_values=[True, 1, "abc", {"x": 1}, JSON_NULL_MEMBER, None],
        dim_types={"payload": "JSONB"},
    )
    sql = build_denominator_requery_sql(spec)
    expected = r""""payload" IN ('true'::jsonb, '1'::jsonb, '"abc"'::jsonb, '{"x":1}'::jsonb, 'null'::jsonb)"""
    assert expected in sql
    assert r""""payload" IS NULL""" in sql
    assert r""""payload" IN (TRUE""" not in sql


def test_g13_dr002_requery_partition_preserves_exact_decimal_literal():
    from src.dax.mdx_calc_members import DenomReQuerySpec, build_denominator_requery_sql

    spec = DenomReQuerySpec(
        calc_name="Ratio", measure_name="Amount", agg="avg",
        model_slug="demo", partition_key=("all",),
        partition_dims=["revenue"],
        partition_values=[Decimal("12345678901234567890.123400")],
        dim_types={"revenue": "NUMERIC"},
    )
    sql = build_denominator_requery_sql(spec)
    assert '"revenue" = 12345678901234567890.123400' in sql
    assert "'12345678901234567890.123400'" not in sql



def test_g13_dr005_discovered_jsonb_json_null_round_trips_to_distinct_filter():
    from src.dax.mdschema import _resolve_member_key_path
    from src.dax.xmla_server import _correlated_filter_sql
    from shared.typed_member_ref import encode_member_key_token

    members = [
        {"name": "", "key": "", "value": None,
         "member_ref": "[payload].[payload].[" + encode_member_key_token(JSON_NULL_MEMBER) + "]"},
        {"name": "", "key": "", "value": None,
         "member_ref": "[payload].[payload].[" + encode_member_key_token(None) + "]"},
    ]
    assert set(members[0]) == set(members[1])  # no response-contract sidecar
    json_null_key, = _resolve_member_key_path(members[0], "", "", 0, {0: members}, None)
    sql_null_key, = _resolve_member_key_path(members[1], "", "", 0, {0: members}, None)
    assert json_null_key is JSON_NULL_MEMBER
    assert sql_null_key is None
    assert _correlated_filter_sql(
        {"any": [[("payload", json_null_key)]]}, _quote, {"payload": "JSONB"},
    ) == r""""payload" = 'null'::jsonb"""
    assert _correlated_filter_sql(
        {"any": [[("payload", sql_null_key)]]}, _quote, {"payload": "JSONB"},
    ) == r""""payload" IS NULL"""


def test_g13_dr005_topn_decodes_asyncpg_jsonb_text_but_keeps_sql_null():
    predicate = _topn_member_predicate(
        detail_rows=[
            {"payload": "true"}, {"payload": "false"}, {"payload": "1"},
            {"payload": "0"}, {"payload": "\"abc\""},
            {"payload": '{"x":1}'}, {"payload": "[true]"},
            {"payload": "null"}, {"payload": None},
        ],
        grain_dim_cols=["payload"], quote_fn=_quote,
        dim_type_map={"payload": "JSONB"},
        decode_jsonb_driver_text=True,
    )
    assert predicate == r"""("payload" IN ('true'::jsonb, 'false'::jsonb, '1'::jsonb, '0'::jsonb, '"abc"'::jsonb, '{"x":1}'::jsonb, '[true]'::jsonb, 'null'::jsonb) OR "payload" IS NULL)"""


def test_g13_rev008_jsonb_predicates_preserve_nested_decimal_precision():
    amount = Decimal("1.25000000000000001")
    assert _where_literal({"amount": amount}, "JSONB") == "'{\"amount\":1.25000000000000001}'::jsonb"
    assert _where_literal([amount], "JSONB") == "'[1.25000000000000001]'::jsonb"
    assert _where_literal(None, "JSONB") == "NULL"
    assert _where_literal(JSON_NULL_MEMBER, "JSONB") == "'null'::jsonb"


def test_g13_rev008_topn_predicate_preserves_nested_decimal_precision():
    predicate = _topn_member_predicate(
        detail_rows=[{"payload": {"amount": Decimal("1.25000000000000001")}}],
        grain_dim_cols=["payload"], quote_fn=_quote,
        dim_type_map={"payload": "JSONB"},
    )
    assert str(Decimal('1.25000000000000001')) in predicate



def test_hierarchy_decimal_type_tags_restore_exact_key_path():
    from decimal import Decimal
    from src.dax.mdschema import _resolve_member_key_path

    member = {
        "value": "1.230", "value_type": "decimal", "value_present": True,
        "value_path": ["9007199254740993.230", "1.230"],
        "value_path_types": ["decimal", "decimal"],
    }
    path = _resolve_member_key_path(member, "leaf", "", 1, {1: [member]}, None)
    assert path == [Decimal("9007199254740993.230"), Decimal("1.230")]
    assert all(type(value) is Decimal for value in path)

    flat = {"value": "1.230", "value_type": "decimal", "value_present": True}
    scalar, = _resolve_member_key_path(flat, "leaf", "", 0, {0: [flat]}, None)
    assert scalar == Decimal("1.230") and type(scalar) is Decimal
