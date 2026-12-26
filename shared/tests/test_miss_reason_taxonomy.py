"""Bug-8071 — a miss reason must say what remediation it implies.

``QueryMissLog.miss_reason`` was write-only state: the router overwrote it on
every repeat and no optimizer consumer read it. So a query pattern that missed
400 times because its aggregate was STALE was indistinguishable from one that
missed 400 times because no aggregate covered its grain, and both counted
equally as evidence to build a new aggregate. Building a second aggregate for a
stale one duplicates storage and CTAS cost and fixes nothing.

This module is the single place that maps a reason code to a remediation class,
so the router (producer) and the optimizer (consumer) cannot disagree.
"""
from __future__ import annotations

import pytest

from shared.miss_reason_taxonomy import (
    BUILD,
    INELIGIBLE,
    REPAIR,
    classified_reason_codes,
    classify_reason,
    classify_reason_counts,
    split_reason_codes,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("code", [
    "grain_missing", "select_dim_missing", "measure_missing",
    "stat_type_mismatch", "exact_grain_mismatch", "no_measures_no_grain",
    "no_aggregate", "exactness_rejected",
])
def test_coverage_gaps_classify_as_build(code):
    """Nothing covers this shape -> a new aggregate is the right remediation."""
    assert classify_reason(code) == BUILD


@pytest.mark.parametrize("code", [
    "stale", "stale_overdue", "freshness", "version_mismatch",
    "physical_identity_missing", "physical_schema_mismatch", "physical_schema_unproven",
    "storage_binding_mismatch",
])
def test_unservable_artifact_classifies_as_repair(code):
    """An artifact EXISTS but could not serve. A second aggregate fixes nothing;
    the remediation is a refresh or a redeploy."""
    assert classify_reason(code) == REPAIR


@pytest.mark.parametrize("code", [
    "passthrough", "multi_table", "unresolvable_where", "unresolvable_order",
    "quantile_proof_failed", "time_period_non_additive",
    "variant_anchor_unproven", "period_variant_unproven",
    "population_unprovable_model",
    "connection_behaviour_differs", "rewrite_unsupported", "not_rls_safe",
    "artifact_generation_changed", "target_arithmetic_overflow",
])
def test_unacceleratable_queries_classify_as_ineligible(code):
    assert classify_reason(code) == INELIGIBLE


def test_population_unprovable_model_is_ineligible():
    """Bug-8789: a model-level fault (cyclic component / unresolvable anchor)
    means NO aggregate can serve — the optimizer must not attempt a build."""
    assert classify_reason("population_unprovable_model") == INELIGIBLE


def test_join_population_mismatch_is_build_evidence_a_narrower_aggregate_can_serve():
    """Bug-8779. Both matchers emit this when an artifact's materialised row
    population is not provably the query's own (Bug-8664 aggregate / Bug-8580
    pocket).

    The proof is over the CANDIDATE's plan, not the query's shape: ``needed``
    comes from the candidate's OWN grain and measures, and the dominant refusal
    is ``extra = plan - kept`` — relations the aggregate joined and the query did
    not. The matcher admits candidates whose grain is a SUPERSET of the query's,
    so an aggregate built at exactly the query's grain joins exactly the query's
    relations and IS provable (query-router
    test_bug_8664_aggregate_join_population.py::
    test_a_narrower_aggregate_at_the_query_grain_is_proven_where_the_broad_one_is_not).

    Classifying it INELIGIBLE removed the only build evidence for a shape a
    narrower aggregate would serve correctly — Bug-8466's failure class."""
    assert classify_reason("join_population_mismatch") == BUILD
    assert classify_reason("aggregate_skip:join_population_mismatch") == BUILD
    # It is nonetheless EXPLICITLY classified, not fail-open: the parity guard
    # is what makes the next new code a loud failure (Bug-8779).
    assert "join_population_mismatch" in classified_reason_codes()
    # Any BUILD code wins the join, so it stays BUILD beside a coverage gap...
    assert classify_reason(
        "aggregate_skip:join_population_mismatch,grain_missing"
    ) == BUILD
    # ...and beside a REPAIR code too, matching every other BUILD entry.
    assert classify_reason(
        "aggregate_skip:join_population_mismatch,stale"
    ) == BUILD


def test_every_classified_code_is_reachable_through_classify_reason():
    """``classified_reason_codes`` is what the producer/consumer parity guard
    enumerates, so it must not drift from the table it reports on."""
    codes = classified_reason_codes()
    assert "join_population_mismatch" in codes
    assert "population_plan_mismatch" in codes
    assert "population_unprovable_model" in codes
    assert "persona_scope" in codes          # conditional, but classified
    assert "some_future_reason" not in codes
    for code in codes:
        assert classify_reason(code) in {BUILD, REPAIR, INELIGIBLE}


def test_persona_scope_alone_is_build_evidence_not_ineligible():
    """Fable R1 finding 3. Miss rows recorded before aggregates lost their
    persona carry persona_scope when a candidate belonged to a DIFFERENT persona,
    not when the query could not be accelerated. Calling it INELIGIBLE would
    refuse demand that may still be unserved."""
    assert classify_reason("persona_scope") == BUILD
    assert classify_reason("aggregate_skip:persona_scope") == BUILD


def test_persona_scope_defers_to_any_other_code_in_a_joined_reason():
    """Fable R2 finding 3. The stored reason flattens every candidate's skip
    code, losing candidate identity. In ``stale,persona_scope`` the STALE
    candidate must have been persona-COMPATIBLE — the persona gate runs before
    staleness is evaluated — so the remediation is to refresh it, not to build a
    second aggregate. persona_scope only decides when nothing else does."""
    assert classify_reason("aggregate_skip:stale,persona_scope") == REPAIR
    assert classify_reason("aggregate_skip:version_mismatch,persona_scope") == REPAIR
    assert classify_reason("aggregate_skip:passthrough,persona_scope") == INELIGIBLE
    # A genuine coverage gap alongside it still wins.
    assert classify_reason("aggregate_skip:grain_missing,persona_scope") == BUILD


@pytest.mark.parametrize("reason", [
    None, "", "unknown_reason", "aggregate_skip:stale,unknown_reason",
    "An unrecognized fallback",
    "No active aggregate covers the requested grain and measures",
])
def test_unknown_reasons_cannot_supply_build_demand(reason):
    assert classify_reason(reason) != BUILD


def test_joined_reason_is_split_and_build_wins():
    """The router joins several skip tokens into one string. A joined reason
    that contains ANY coverage gap is build evidence — the split must never be
    able to suppress a genuine gap."""
    assert split_reason_codes("aggregate_skip:stale,grain_missing") == [
        "stale", "grain_missing",
    ]
    assert classify_reason("aggregate_skip:stale,grain_missing") == BUILD
    # REPAIR beats INELIGIBLE: an existing-but-unservable artifact is actionable.
    assert classify_reason("aggregate_skip:stale,passthrough") == REPAIR
    # persona_scope is conditional and does not override REPAIR here — see
    # test_persona_scope_defers_to_any_other_code_in_a_joined_reason.
    assert classify_reason("aggregate_skip:passthrough,multi_table") == INELIGIBLE


def test_history_splits_occurrences_across_classes():
    history = [
        {"reason": "grain_missing", "occurrence_count": 400},
        {"reason": "stale", "occurrence_count": 3},
        {"reason": "passthrough", "occurrence_count": 2},
    ]
    totals = classify_reason_counts(history, "stale", 405)
    assert totals == {BUILD: 400, REPAIR: 3, INELIGIBLE: 2}


def test_missing_history_falls_back_to_the_current_reason():
    """A row written before the histogram column existed must behave exactly as
    it did before — the whole count attributed via its current miss_reason."""
    assert classify_reason_counts(None, "stale", 50) == {
        BUILD: 0, REPAIR: 50, INELIGIBLE: 0,
    }
    assert classify_reason_counts([], "grain_missing", 50) == {
        BUILD: 50, REPAIR: 0, INELIGIBLE: 0,
    }


def test_evicted_history_shortfall_is_not_lost():
    """The history is bounded, so a high-cardinality row can record fewer
    occurrences than its counter. The shortfall must be attributed, not dropped:
    a vanished occurrence is a silently under-counted coverage gap."""
    history = [{"reason": "stale", "occurrence_count": 10}]
    totals = classify_reason_counts(history, "grain_missing", 100)
    assert totals[REPAIR] == 10
    assert totals[BUILD] == 90
    assert sum(totals.values()) == 100


def test_evicted_class_summary_preserves_the_original_class_totals():
    history = [
        {
            "class_totals": {BUILD: 7, REPAIR: 11, INELIGIBLE: 3},
            "occurrence_count": 21,
        },
        {"reason": "grain_missing", "occurrence_count": 2},
    ]

    assert classify_reason_counts(history, "stale", 23) == {
        BUILD: 9, REPAIR: 11, INELIGIBLE: 3,
    }


def test_malformed_history_entries_are_ignored_not_fatal():
    history = [
        "not a dict",
        {"reason": "grain_missing", "occurrence_count": "seven"},
        {"reason": "grain_missing", "occurrence_count": 5},
        {"reason": "stale", "occurrence_count": -3},
    ]
    totals = classify_reason_counts(history, "grain_missing", 5)
    assert totals == {BUILD: 5, REPAIR: 0, INELIGIBLE: 0}


# ---------------------------------------------------------------------------
# F-009-11 / F-102-09 (Bug-8754) — deliberate source-fallback prose is
# INELIGIBLE (do-not-build), not fail-open BUILD evidence.
# ---------------------------------------------------------------------------


def test_force_route_source_prose_is_ineligible():
    """A force_route=source drill must not buy an aggregate. The exact prose the
    router emits (router.py force_route=source guard) classifies INELIGIBLE."""
    reason = "force_route=source set on request; aggregate + pocket matchers bypassed"
    assert classify_reason(reason) == INELIGIBLE


def test_disabled_model_prose_is_ineligible():
    """A disabled model / disabled aggregations is do-not-build: building an
    aggregate cannot serve a model whose routing is off."""
    assert classify_reason("Model is disabled; aggregate routing bypassed") == INELIGIBLE
    assert classify_reason("Aggregations are disabled for this model") == INELIGIBLE


def test_build_signal_still_wins_over_prose_in_a_join():
    """A joined reason with a real BUILD code is still BUILD — the prose leg only
    decides when it is the sole code."""
    assert classify_reason("aggregate_skip:grain_missing,stale") == BUILD


def test_invalid_object_and_rls_skip_prose_classification():
    """Invalid-object and RLS bypass verdicts separate aggregate and pocket exclusion."""
    from datetime import datetime, timezone
    from shared.miss_reason_taxonomy import (
        classify_execution_reason,
        dated_build_reason_evidence,
        legacy_runs_prove_build,
        is_invalid_object_reason,
        is_pocket_excluded_reason,
    )

    invalid = "Query references invalid semantic objects — routed to source (dimension:old)"
    rls_pocket_ok = (
        "Row security active (1 rule(s): r1); aggregate matching skipped; "
        "no RLS-safe pocket matched; source route with predicate injection"
    )
    rls_both_skipped = (
        "Row security active (1 rule(s): r1); aggregate matching skipped; "
        "pocket matching skipped; source route with predicate injection"
    )
    assert classify_reason(invalid) == INELIGIBLE
    assert classify_reason(rls_pocket_ok) == INELIGIBLE
    assert classify_reason(rls_both_skipped) == INELIGIBLE
    assert is_invalid_object_reason(invalid)
    assert not is_invalid_object_reason(rls_both_skipped)
    assert is_pocket_excluded_reason(invalid)
    assert is_pocket_excluded_reason(rls_both_skipped)
    assert not is_pocket_excluded_reason(rls_pocket_ok)
    # A gate's code says whether pocket matching was skipped too, alone or
    # joined with an annotation; a detail-row request still tries pockets.
    assert is_pocket_excluded_reason("aggregate_skip:model_disabled")
    assert is_pocket_excluded_reason(
        "aggregate_skip:model-change-affecting-the-query,aggregations_disabled"
    )
    assert is_pocket_excluded_reason("aggregate_skip:row_security_raw_route")
    assert not is_pocket_excluded_reason("aggregate_skip:raw_detail_rows")
    assert not is_pocket_excluded_reason("aggregate_skip:model_disabled_elsewhere")
    assert not is_pocket_excluded_reason("aggregate_skip:grain_missing")

    t1 = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc)
    evidence = list(dated_build_reason_evidence([
        {"reason": "grain_missing", "occurrence_count": 4,
         "first_seen_at": t1.isoformat(), "last_seen_at": t2.isoformat()},
        {"reason": invalid, "occurrence_count": 2,
         "first_seen_at": t2.isoformat(), "last_seen_at": t2.isoformat()},
        {"reason": "grain_missing", "occurrence_count": 3},
        {"reason": "", "occurrence_count": 7,
         "first_seen_at": t1.isoformat(), "last_seen_at": t2.isoformat()},
        {"class_totals": {BUILD: 10, INELIGIBLE: 1}, "occurrence_count": 11,
         "first_seen_at": t1.isoformat(), "last_seen_at": t2.isoformat()},
    ]))
    assert evidence == [(4, t1, t2)]
    assert classify_execution_reason({"uses_invalid_objects": True}, None) == INELIGIBLE
    assert classify_execution_reason(None, {"reason": invalid}) == INELIGIBLE
    assert classify_execution_reason({"counted_miss_reason": "grain_missing"}, None) is None
    assert classify_execution_reason(
        {"counted_miss": True, "counted_miss_reason": "aggregate_skip:measure_missing"}, None,
    ) == BUILD
    # The stored reason names the pocket's refusal; the route keeps the aggregates' own codes.
    pocket = {"counted_miss": True, "counted_miss_reason": "pocket_skip:join_population_mismatch"}
    assert classify_execution_reason(pocket, {"aggregate_skipped_reasons": ["grain_missing"]}) == BUILD
    assert classify_execution_reason(pocket, {"aggregate_skipped_reasons": ["stale"]}) == REPAIR
    assert classify_execution_reason(pocket, None) is None

    build = {"reason": "grain_missing", "occurrence_count": 4,
             "first_seen_at": t1.isoformat(), "last_seen_at": t2.isoformat()}
    assert legacy_runs_prove_build([build], 4, 3)
    assert not legacy_runs_prove_build([build], 4, 5)
    assert not legacy_runs_prove_build([build], 5, 4)
    assert not legacy_runs_prove_build([build, {"class_totals": {BUILD: 1}}], 4, 4)
