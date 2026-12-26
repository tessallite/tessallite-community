import base64
import importlib.util
import json
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from src.api.routes import _wizard_member_ref
from shared.typed_member_ref import decode_member_key_token


def _payload(reference):
    token = reference.split(".[", 2)[2].rstrip("]").replace("]]", "]")
    assert token.startswith("~TessalliteKey:v1:~")
    tag, payload = token[len("~TessalliteKey:v1:~"):].split(":", 1)
    return tag, json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def test_wizard_member_refs_round_trip_structured_values():
    obj = {"z": [True, None], "a": 1}
    for value in (obj, [obj, 2], True, 1):
        assert _payload(_wizard_member_ref("payload", value))[1] == value


def test_wizard_object_refs_are_order_independent():
    assert _wizard_member_ref("payload", {"b": 2, "a": 1}) == _wizard_member_ref("payload", {"a": 1, "b": 2})


def test_wizard_reference_round_trips_connector_native_exact_scalars():
    values = [
        Decimal("12345678901234567890.123456789012345678901"),
        date(2026, 10, 23),
        datetime.fromisoformat("2026-10-23T17:19:00.123456+01:00"),
    ]
    for value in values:
        reference = _wizard_member_ref("key", value)
        token = reference.rsplit("[", 1)[1].rstrip("]")
        assert decode_member_key_token(token) == value
        assert type(decode_member_key_token(token)) is type(value)


@pytest.mark.parametrize("literal,canonical,jsonb_member,expected_grammar", [
    ("12", 12, False, "key"),
    ("12.00", 12, False, "key"),
    ("12.3400", Decimal("12.34"), False, "key"),
    ("12.34", Decimal("12.34"), False, "key"),
    ("-0.00", 0, False, "key"),
    ("9007199254740993.1234567890123456789010",
     Decimal("9007199254740993.123456789012345678901"), False, "key"),
    ("2025", "2025", True, "key"),
    ("2025", "2025", False, "key"),
    ("North]East", "North]East", False, "caption"),
    ("North]East", "North]East", True, "caption"),
    (" (aLl) ", " (aLl) ", False, "key"),
])
def test_member_reference_matches_xmla_identity(
    literal, canonical, jsonb_member, expected_grammar, monkeypatch,
):
    """HTTP discovery and XMLA identify the same member."""
    # Load the gateway's actual producer without replacing the router's src
    # package. This module depends only on the shared member codec. A module
    # is registered before it executes, as an import does: its dataclasses
    # resolve their annotations through sys.modules.
    path = Path(__file__).resolve().parents[2] / "gateway/src/dax/member_uname.py"
    spec = importlib.util.spec_from_file_location("gateway_member_uname", path)
    gateway_members = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, gateway_members)
    spec.loader.exec_module(gateway_members)

    value = literal if isinstance(canonical, str) else Decimal(literal)
    reference = _wizard_member_ref("Key", value, jsonb_member=jsonb_member)
    assert reference == gateway_members.canonical_member_uname(
        "[Key].[Key]", "Key", [value], is_multi_level=False,
    )
    _, _, grammar, keys = gateway_members.parse_member_uname(reference)
    assert grammar == expected_grammar
    assert keys == [canonical]
    assert type(keys[0]) is type(canonical)
    if grammar == "caption":
        members = gateway_members.LegacyMemberIndex()
        members.add("matching key", canonical, None, flat=True)
        members.add("matching caption", "different key", canonical, flat=True)
        assert members.resolve_caption(keys[0], prefer_text_key=True) == "matching key"
