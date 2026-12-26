"""/discover/members names an attribute's level after the attribute (Bug-11502).

modely has a Geography Channel hierarchy whose first level, Country, is keyed
on country_code. The members of the flat attribute country_code are on the
attribute's own level, as MDSCHEMA_LEVELS and the Execute path say; they were
reported on Country.
"""
from src.api.routes import _flat_attribute_members


def test_members_and_level_are_named_after_the_attribute():
    members, levels = _flat_attribute_members(
        [{"country_code": "DE"}, {"country_code": "FR"}], "country_code", None,
    )
    assert levels == ["country_code"]
    assert [(m["name"], m["level"], m["ordinal"]) for m in members] == [
        ("DE", "country_code", 0), ("FR", "country_code", 1),
    ]


def test_a_display_column_is_the_caption_and_the_key_stays_the_identity():
    members, _ = _flat_attribute_members(
        [{"country_code": "DE", "_display": "Germany"}, {"country_code": "FR", "_display": None}],
        "country_code", "_display",
    )
    assert [(m["key"], m["caption"]) for m in members] == [("DE", "Germany"), ("FR", "FR")]

def test_discovery_api_preserves_typed_values_and_legacy_text_keys():
    from src.api.routes import DiscoverMembersResponse

    rows = [
        {"account_type": value}
        for value in (2026, 0, True, False, None, "", "(blank)")
    ]
    members, levels = _flat_attribute_members(rows, "account_type", None)
    payload = DiscoverMembersResponse(members=members, levels=levels).model_dump(mode="json")

    assert payload["levels"] == ["account_type"]
    assert len(payload["members"]) == len(rows)
    expected = [(type(value).__name__, value) for value in (2026, 0, True, False, None, "", "(blank)")]
    actual = [(type(member["value"]).__name__, member["value"]) for member in payload["members"]]
    assert actual == expected
    assert [member["key"] for member in payload["members"]] == ["2026", "0", "True", "False", "", "", "(blank)"]


def test_member_discovery_publishes_lossless_wizard_references():
    from src.api.routes import _wizard_member_ref

    assert _wizard_member_ref("account_type", 9007199254740993) == (
        "[account_type].[account_type].[~TessalliteKey:v1:~i:OTAwNzE5OTI1NDc0MDk5Mw]"
    )
    assert _wizard_member_ref("account_type", 1.0) == (
        "[account_type].[account_type].[~TessalliteKey:v1:~f:MS4w]"
    )
    assert _wizard_member_ref("account_type", 0.0) == (
        "[account_type].[account_type].[~TessalliteKey:v1:~f:MC4w]"
    )


def test_g13_dr005_jsonb_discovery_decodes_json_null_into_existing_member_ref():
    from src.api.routes import _flat_attribute_members, _member_ref_is_json_null

    members, levels = _flat_attribute_members(
        [{"payload": "null"}, {"payload": None}, {"payload": "true"}],
        "payload", None, jsonb_member=True,
    )
    assert levels == ["payload"]
    assert [member["value"] for member in members] == [None, None, True]
    assert _member_ref_is_json_null(members[0]["member_ref"])
    assert not _member_ref_is_json_null(members[1]["member_ref"])
    assert members[2]["value"] is True
    assert all("value_is_json_null" not in member for member in members)


def test_g13_rev007_jsonb_discovery_publishes_typed_canonical_member_ref():
    from decimal import Decimal
    from shared.typed_member_ref import encode_jsonb_member_key_token
    from src.api.routes import _flat_attribute_members

    members, _ = _flat_attribute_members(
        [{"payload": '{"amount":1.25000000000000001}'},
         {"payload": "null"}, {"payload": None},
         {"payload": "1"}, {"payload": '"1"'}],
        "payload", None, jsonb_member=True,
    )
    assert members[0]["member_ref"] == (
        "[payload].[payload].[" + encode_jsonb_member_key_token(
            {"amount": Decimal("1.25000000000000001")},
        ) + "]"
    )
    assert members[1]["member_ref"] != members[2]["member_ref"]
    for member, key in zip(members[3:], (1, "1"), strict=True):
        assert type(member["value"]) is type(key) and member["value"] == key
        token = encode_jsonb_member_key_token(key, for_unique_name=True)
        assert member["member_ref"] == f"[payload].[payload].[{token}]"

def test_an_empty_display_value_falls_back_to_the_key():
    """Owner answer (questions_issue-group-2-rowsec.md): an empty caption shows the key."""
    members, _ = _flat_attribute_members(
        [{"country_code": "DE", "_display": ""}, {"country_code": "FR", "_display": "  "}],
        "country_code", "_display",
    )
    assert [(m["key"], m["caption"]) for m in members] == [("DE", "DE"), ("FR", "FR")]
