"""P4.1 proven AS_OF watermark producers."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from shared.saved_result_as_of import (
    apply_proven_as_of_watermark,
    normalize_proven_as_of_watermark,
    read_proven_as_of_watermark,
)
from shared.saved_result_legality import (
    FreshnessMode,
    LegalityReason,
    RequestedFreshness,
    evaluate_requested_freshness,
)


def test_normalize_accepts_datetime_and_iso():
    instant = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)
    assert normalize_proven_as_of_watermark(instant) == instant.isoformat()
    assert normalize_proven_as_of_watermark(instant.isoformat()) == instant.isoformat()
    assert normalize_proven_as_of_watermark("  ") is None
    assert normalize_proven_as_of_watermark(None) is None
    assert normalize_proven_as_of_watermark("connector-v3") == "connector-v3"


def test_apply_stamps_and_clears_without_inventing_from_refresh_time():
    artifact = SimpleNamespace(
        proven_as_of_watermark="stale-proof",
        last_refreshed_at=datetime(2026, 9, 14, 15, 0, tzinfo=timezone.utc),
    )
    # Refresh without proof clears prior stamp.
    assert apply_proven_as_of_watermark(artifact, None) is None
    assert artifact.proven_as_of_watermark is None
    # Explicit connector proof stamps.
    stamped = apply_proven_as_of_watermark(
        artifact, datetime(2026, 9, 1, tzinfo=timezone.utc)
    )
    assert stamped == datetime(2026, 9, 1, tzinfo=timezone.utc).isoformat()
    assert artifact.proven_as_of_watermark == stamped
    # last_refreshed_at alone is never used as proof by the producer.
    assert read_proven_as_of_watermark(artifact) == stamped


def test_read_falls_back_to_source_data_version_for_evidence_rows():
    evidence = SimpleNamespace(source_data_version="src-42")
    assert read_proven_as_of_watermark(evidence) == "src-42"


def test_as_of_legal_only_when_producer_stamp_matches_request():
    now = datetime(2026, 9, 14, 18, 0, tzinfo=timezone.utc)
    as_of = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)
    artifact = SimpleNamespace(
        proven_as_of_watermark=None,
        last_refreshed_at=now,
    )
    req = RequestedFreshness(mode=FreshnessMode.AS_OF, as_of=as_of)
    unproven = evaluate_requested_freshness(
        requested=req,
        last_refreshed_at=artifact.last_refreshed_at,
        now=now,
        proven_as_of_watermark=read_proven_as_of_watermark(artifact),
    )
    assert not unproven.ok and unproven.reason == LegalityReason.AS_OF_UNPROVEN

    apply_proven_as_of_watermark(artifact, as_of)
    proven = evaluate_requested_freshness(
        requested=req,
        last_refreshed_at=artifact.last_refreshed_at,
        now=now,
        proven_as_of_watermark=read_proven_as_of_watermark(artifact),
    )
    assert proven.ok
