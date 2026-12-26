"""P4.1 saved-result legality: CURRENT / MAX_AGE / provable AS_OF + identity."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from shared.saved_result_legality import (
    FreshnessMode,
    LegalityReason,
    RequestedFreshness,
    evaluate_identity_legality,
    evaluate_requested_freshness,
    parse_requested_freshness,
)


NOW = datetime(2026, 9, 14, 15, 0, tzinfo=timezone.utc)
FRESH_AT = NOW - timedelta(hours=1)


def test_parse_default_is_current():
    req = parse_requested_freshness(None)
    assert req.mode is FreshnessMode.CURRENT
    assert req.max_age_seconds is None
    assert req.as_of is None


def test_parse_max_age_requires_positive_seconds():
    with pytest.raises(ValueError, match="positive max_age_seconds"):
        parse_requested_freshness({"mode": "MAX_AGE"})
    with pytest.raises(ValueError, match="positive max_age_seconds"):
        parse_requested_freshness({"mode": "MAX_AGE", "max_age_seconds": 0})


def test_parse_as_of_requires_timestamp():
    with pytest.raises(ValueError, match="requires as_of"):
        parse_requested_freshness({"mode": "AS_OF"})


def test_current_requires_a_servable_generation():
    ok = evaluate_requested_freshness(
        requested=RequestedFreshness(mode=FreshnessMode.CURRENT),
        last_refreshed_at=FRESH_AT,
        now=NOW,
        status_servable=True,
    )
    assert ok.ok

    stale = evaluate_requested_freshness(
        requested=None,
        last_refreshed_at=FRESH_AT,
        now=NOW,
        is_stale=True,
        status_servable=True,
    )
    assert not stale.ok and stale.reason == LegalityReason.STALE

    missing = evaluate_requested_freshness(
        requested=None,
        last_refreshed_at=None,
        now=NOW,
        status_servable=True,
    )
    assert not missing.ok and missing.reason == LegalityReason.FRESHNESS


def test_max_age_window():
    req = RequestedFreshness(mode=FreshnessMode.MAX_AGE, max_age_seconds=7200)
    within = evaluate_requested_freshness(
        requested=req,
        last_refreshed_at=FRESH_AT,
        now=NOW,
        status_servable=True,
    )
    assert within.ok

    old = evaluate_requested_freshness(
        requested=req,
        last_refreshed_at=NOW - timedelta(hours=3),
        now=NOW,
        status_servable=True,
    )
    assert not old.ok and old.reason == LegalityReason.MAX_AGE_EXCEEDED


def test_as_of_only_with_matching_proof():
    as_of = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    req = RequestedFreshness(mode=FreshnessMode.AS_OF, as_of=as_of)

    unproven = evaluate_requested_freshness(
        requested=req,
        last_refreshed_at=FRESH_AT,
        now=NOW,
        status_servable=True,
        proven_as_of_watermark=None,
    )
    assert not unproven.ok and unproven.reason == LegalityReason.AS_OF_UNPROVEN

    # last_refreshed_at alone is not historical proof
    mismatched = evaluate_requested_freshness(
        requested=req,
        last_refreshed_at=as_of,
        now=NOW,
        status_servable=True,
        proven_as_of_watermark=None,
    )
    assert not mismatched.ok and mismatched.reason == LegalityReason.AS_OF_UNPROVEN

    proven = evaluate_requested_freshness(
        requested=req,
        last_refreshed_at=FRESH_AT,
        now=NOW,
        status_servable=True,
        proven_as_of_watermark=as_of,
    )
    assert proven.ok


def test_identity_version_and_physical():
    vid = "11111111-1111-1111-1111-111111111111"
    bad = evaluate_identity_legality(
        deployed_version_id=vid,
        deploy_epoch=2,
        built_for_version_id=vid,
        built_for_epoch=1,
        physical_table_name="agg_t",
    )
    assert not bad.ok and bad.reason == LegalityReason.VERSION_MISMATCH

    missing = evaluate_identity_legality(
        deployed_version_id=None,
        physical_table_name=None,
    )
    assert not missing.ok and missing.reason == LegalityReason.PHYSICAL_IDENTITY_MISSING

    persona = evaluate_identity_legality(
        artifact_persona_id="p1",
        request_persona_id="p2",
        physical_table_name="agg_t",
    )
    assert not persona.ok and persona.reason == LegalityReason.PERSONA_SCOPE


def test_physical_schema_legality():
    from shared.saved_result_legality import evaluate_physical_schema_legality

    assert evaluate_physical_schema_legality(
        physical_table_name="agg_t"
    ).ok

    missing = evaluate_physical_schema_legality(physical_table_name="")
    assert not missing.ok and missing.reason == LegalityReason.PHYSICAL_IDENTITY_MISSING

    unproven = evaluate_physical_schema_legality(
        physical_table_name="agg_t",
        expected_columns={"a", "b"},
        actual_columns=None,
    )
    assert not unproven.ok and unproven.reason == LegalityReason.PHYSICAL_SCHEMA_UNPROVEN

    mismatch = evaluate_physical_schema_legality(
        physical_table_name="agg_t",
        expected_columns={"a", "b"},
        actual_columns={"a"},
    )
    assert not mismatch.ok and mismatch.reason == LegalityReason.PHYSICAL_SCHEMA_MISMATCH

    ok = evaluate_physical_schema_legality(
        physical_table_name="agg_t",
        expected_columns={"a", "b"},
        actual_columns={"a", "b", "c"},
    )
    assert ok.ok
