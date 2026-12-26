"""P4.2 — working-table selection-time physical checks."""
from __future__ import annotations

from shared.db.runtime_workarea_contracts import WorkareaColumn
from shared.saved_result_physical_probe import PhysicalProbeResult
from shared.workarea_physical_selection import (
    WorkareaSelectionStatus,
    covering_aggregate_blocks_workarea_admission,
    evaluate_workarea_probe,
    expected_workarea_column_names,
)


def test_expected_column_names():
    cols = [
        WorkareaColumn("shared_region", "INTEGER"),
        WorkareaColumn("value", "NUMERIC"),
    ]
    assert expected_workarea_column_names(cols) == frozenset(
        {"shared_region", "value"}
    )


def test_probe_ok_with_matching_schema():
    probe = PhysicalProbeResult.ok({"shared_region", "value"})
    verdict = evaluate_workarea_probe(
        probe, expected_columns={"shared_region", "value"}
    )
    assert verdict.ok
    assert not verdict.planning_miss


def test_probe_missing_is_planning_miss():
    verdict = evaluate_workarea_probe(PhysicalProbeResult.missing())
    assert verdict.status is WorkareaSelectionStatus.MISSING
    assert verdict.planning_miss


def test_probe_schema_mismatch_is_planning_miss():
    probe = PhysicalProbeResult.ok({"shared_region"})
    verdict = evaluate_workarea_probe(
        probe, expected_columns={"shared_region", "value"}
    )
    assert verdict.status is WorkareaSelectionStatus.SCHEMA_MISMATCH
    assert verdict.planning_miss


def test_probe_unavailable_is_not_planning_miss():
    verdict = evaluate_workarea_probe(PhysicalProbeResult.unavailable())
    assert verdict.status is WorkareaSelectionStatus.UNAVAILABLE
    assert not verdict.planning_miss
    assert not verdict.ok


def test_covering_aggregate_blocks_admission():
    assert covering_aggregate_blocks_workarea_admission(
        covering_aggregate_ready=True
    )
    assert not covering_aggregate_blocks_workarea_admission(
        covering_aggregate_ready=False
    )


def test_schema_fingerprint_is_stable_and_order_independent():
    from shared.workarea_physical_selection import schema_fingerprint_for_columns

    a = [
        WorkareaColumn("shared_region", "INTEGER"),
        WorkareaColumn("value", "NUMERIC"),
    ]
    b = list(reversed(a))
    assert schema_fingerprint_for_columns(a) == schema_fingerprint_for_columns(b)
    assert len(schema_fingerprint_for_columns(a)) == 64


def test_normalize_semantic_fingerprint_trims_and_caps():
    from shared.workarea_physical_selection import normalize_semantic_fingerprint

    assert normalize_semantic_fingerprint("  abc  ") == "abc"
    assert normalize_semantic_fingerprint("") is None
    assert normalize_semantic_fingerprint(None) is None
    assert len(normalize_semantic_fingerprint("x" * 100) or "") == 64


def test_reservation_from_published_marks_reused():
    import uuid
    from types import SimpleNamespace
    from shared.db.runtime_workarea_lifecycle import reservation_from_published_generation

    generation = SimpleNamespace(
        generation_id=uuid.uuid4(),
        relation_name="operand_" + "a" * 32,
        tenant_id="t1",
        project_id=uuid.uuid4(),
        model_id=uuid.uuid4(),
        byte_count=100,
        reserved_bytes=100,
        row_count=3,
    )
    reservation = reservation_from_published_generation(
        generation,
        request_id=uuid.uuid4(),
        origin_step_id=uuid.uuid4(),
    )
    assert reservation.reused is True
    assert reservation.relation_name == generation.relation_name
    assert reservation.generation_id == generation.generation_id
