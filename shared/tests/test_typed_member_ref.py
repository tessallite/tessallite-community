from datetime import date, datetime, time, timezone
from decimal import Decimal
from uuid import UUID

import pytest

from shared.typed_member_ref import (
    JSON_NULL_MEMBER,
    UnsupportedMemberKeyType,
    decode_member_source_value,
    decode_member_key_token,
    encode_member_key_token,
)


@pytest.mark.parametrize("value", [
    Decimal("12345678901234567890.123456789012345678901"),
    date(2026, 10, 23),
    datetime(2026, 10, 23, 17, 19, 0, 123456, tzinfo=timezone.utc),
    datetime.fromisoformat("2026-10-23T17:19:00.123456+01:00"),
    UUID("12345678-1234-5678-9012-123456789abc"),
    time(17, 19, 0, 123456),
    time.fromisoformat("17:19:00.123456+01:30"),
])
def test_native_exact_scalars_round_trip_with_distinct_versioned_tags(value):
    token = encode_member_key_token(value)
    assert token.startswith("~TessalliteKey:v1:~")
    assert decode_member_key_token(token) == value
    assert type(decode_member_key_token(token)) is type(value)
    # An ordinary text column with the same display value stays a different key.
    assert token != encode_member_key_token(str(value))


def test_legacy_json_and_scalar_references_still_decode():
    assert decode_member_key_token("~TessalliteKey:v1:~i:MQ") == 1
    assert decode_member_key_token("~TessalliteKey:v1:~j:eyJ6IjoxLCJhIjoyfQ") == {"z": 1, "a": 2}
    assert decode_member_key_token("ordinary string key") == "ordinary string key"


@pytest.mark.parametrize("token", [
    "~TessalliteKey:v1:~u:MQ", "~TessalliteKey:v1:~u:bnVsbA",
    "~TessalliteKey:v1:~h:MQ", "~TessalliteKey:v1:~h:bnVsbA",
])
def test_malformed_uuid_and_time_references_remain_opaque(token):
    assert decode_member_key_token(token) == token


def test_unsupported_connector_key_type_is_explicitly_rejected():
    with pytest.raises(UnsupportedMemberKeyType, match="bytes"):
        encode_member_key_token(b"not-json")



def test_json_null_member_round_trips_distinct_from_sql_null():
    sql_null_token = encode_member_key_token(None)
    json_null_token = encode_member_key_token(JSON_NULL_MEMBER)
    assert "~n:" in sql_null_token
    assert "~j:" in json_null_token
    assert decode_member_key_token(sql_null_token) is None
    assert decode_member_key_token(json_null_token) is JSON_NULL_MEMBER


def test_jsonb_decoding_and_member_tokens_preserve_nested_decimal_precision():
    from shared.typed_member_ref import (
        decode_jsonb_source_value, encode_member_key_token,
        decode_member_key_token, serialize_jsonb_value, JSON_NULL_MEMBER,
    )
    value = decode_jsonb_source_value('{"amount":9007199254740993.25,"items":[1.00000000000000001]}')
    expected = {"amount": Decimal("9007199254740993.25"),
                "items": [Decimal("1.00000000000000001")]}
    assert value == expected
    assert type(value["amount"]) is Decimal
    assert type(value["items"][0]) is Decimal
    token = encode_member_key_token(value)
    assert decode_member_key_token(token) == expected
    assert serialize_jsonb_value(value) == '{"amount":9007199254740993.25,"items":[1.00000000000000001]}'
    assert decode_jsonb_source_value("1.0") == Decimal("1.0")
    assert type(decode_jsonb_source_value("1.0")) is Decimal
    assert decode_jsonb_source_value("null") is JSON_NULL_MEMBER
    assert decode_jsonb_source_value(None) is None



def test_jsonb_identity_matches_postgres_numeric_equivalence_recursively():
    from shared.typed_member_ref import encode_jsonb_member_key_token

    assert encode_jsonb_member_key_token(1) == encode_jsonb_member_key_token(Decimal("1.0"))
    assert encode_jsonb_member_key_token(Decimal("0")) == encode_jsonb_member_key_token(Decimal("0.00"))
    assert encode_jsonb_member_key_token({"n": 1}) == encode_jsonb_member_key_token(
        {"n": Decimal("1.0")}
    )
    assert encode_jsonb_member_key_token([Decimal("1.00"), {"n": Decimal("2.0")}]) == encode_jsonb_member_key_token(
        [1, {"n": 2}]
    )
    assert encode_jsonb_member_key_token(None) != encode_jsonb_member_key_token(JSON_NULL_MEMBER)


def test_wide_jsonb_integer_preserves_nested_identity_and_round_trip():
    from shared.typed_member_ref import decode_jsonb_source_value, encode_jsonb_member_key_token

    integer = "8" * 5000
    exact = decode_jsonb_source_value(f'[{{"n": {integer}}}]')
    scaled = decode_jsonb_source_value(f'[{{"n": {integer}.00}}]')
    distinct = decode_jsonb_source_value(f'[{{"n": {integer[:-1]}9}}]')
    token = encode_jsonb_member_key_token(exact)
    assert token == encode_jsonb_member_key_token(scaled)
    assert token != encode_jsonb_member_key_token(distinct)
    assert decode_member_key_token(token) == [{"n": Decimal(integer)}]


@pytest.mark.parametrize("declaration, raw, expected", [
    ("time(3) with time zone", "12:30:00+00:00", time(12, 30, tzinfo=timezone.utc)),
    ("smalldatetime", "2024-04-01T12:30", datetime(2024, 4, 1, 12, 30)),
    ("timestamp(6) without time zone", "unknown", "unknown"),
    ("timestamp_label", "2024-04-01", "2024-04-01"),
    ("timezone", "12:30", "12:30"),
])
def test_member_source_restores_only_declared_temporal_keys(declaration, raw, expected):
    assert decode_member_source_value(raw, declaration) == expected
