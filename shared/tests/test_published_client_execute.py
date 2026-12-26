"""P5.1 published execute-response identity contract."""
from __future__ import annotations

from shared.published_client_execute import (
    REQUIRED_EXECUTE_IDENTITY_FIELDS,
    extract_execute_identity,
    format_execute_identity_footer,
    missing_execute_identity_fields,
)


def test_extract_preserves_receipt_columns_and_truncation():
    identity = extract_execute_identity(
        {
            "columns": ["region", "sales"],
            "rows": [{"region": "N", "sales": 1}],
            "receipt_id": "rec-1",
            "truncated": True,
            "row_limit": 100,
            "route_type": "source",
        }
    )
    assert identity["columns"] == ["region", "sales"]
    assert identity["receipt_id"] == "rec-1"
    assert identity["truncated"] is True
    assert identity["row_limit"] == 100


def test_missing_identity_fields_detects_dropped_receipt():
    assert "receipt_id" in missing_execute_identity_fields(
        {"columns": [], "rows": [], "truncated": False, "row_limit": None}
    )
    assert missing_execute_identity_fields(
        {name: None for name in REQUIRED_EXECUTE_IDENTITY_FIELDS}
    ) == ()


def test_footer_includes_receipt_when_present():
    footer = format_execute_identity_footer(
        {"receipt_id": "abc", "truncated": False, "row_limit": None}
    )
    assert "receipt_id: abc" in footer
