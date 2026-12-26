"""What a query-miss reason means for remediation (Bug-8071).

``QueryMissLog.miss_reason`` records WHY the router fell back to the source. The
optimizer's job is to decide what to DO about it — and those are not the same
question. Three reason classes call for three different actions:

``BUILD``
    No artifact could serve this shape: the grain, a SELECT dimension, a measure
    or a stat was absent. Building an aggregate is the correct remediation, and
    these occurrences are the evidence for it.

``REPAIR``
    An artifact for this shape EXISTS but was not servable at query time —
    stale, overdue, unbuilt, or bound to a superseded model version. Building a
    SECOND aggregate fixes nothing: it duplicates storage and CTAS cost while
    the original keeps failing. The remediation is a refresh or a redeploy.

``INELIGIBLE``
    The query itself cannot be accelerated by an aggregate in its current form
    (a passthrough, a multi-table shape, an unresolvable WHERE/ORDER BY, a
    non-additive time-period rollup, or an unproven quantile or period
    variant). No amount of building helps.

Before this split, the optimizer read no reason at all: every miss occurrence
counted equally toward "build an aggregate here", so a pattern that missed 400
times purely because its aggregate was stale looked exactly like a pattern with
no aggregate at all.

The vocabulary mirrors ``AggregateSkipReason`` in
``query-router/src/routing/aggregate_matcher.py``. That class is the producer;
this module is the single place that says what each of its values IMPLIES, so
the router and the optimizer cannot disagree.

Unrecognized reasons cannot establish build demand. The producer/consumer
parity test uses ``classified_reason_codes()`` to require a classification
when the matcher adds a code.

A reason code carries a SECOND implication beyond its remediation class
(Bug-8792): whether its presence disproves the optimizer's grain-subset coverage
test. A code emitted only AFTER the matcher's grain-coverage gate is the router's
own record that a grain-covering artifact was evaluated and REFUSED, so counting
that artifact as coverage suppresses the very build the ``BUILD`` class exists to
produce. See ``_COVERAGE_REFUTING_REASONS``.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

# Remediation classes.
BUILD = "build"
REPAIR = "repair"
INELIGIBLE = "ineligible"
MODEL_CHANGE_AFFECTING_QUERY = "model-change-affecting-the-query"

# Reason code -> remediation class. Keys are the ``AggregateSkipReason`` values.
_REASON_CLASS: dict[str, str] = {
    MODEL_CHANGE_AFFECTING_QUERY: INELIGIBLE,
    # --- BUILD: nothing covers this shape ---
    "grain_missing": BUILD,
    "select_dim_missing": BUILD,
    "measure_missing": BUILD,
    "stat_type_mismatch": BUILD,
    "exact_grain_mismatch": BUILD,
    "no_measures_no_grain": BUILD,
    # The matcher ran and found no candidate at all (router.py).
    "no_aggregate": BUILD,
    # The exactness validator refused the matcher's chosen (broader) candidate
    # for its grain or a filter column; an aggregate at exactly the query's
    # grain can serve.
    "exactness_rejected": BUILD,
    # Bug-8779 (classification corrected by deep review 2026-08-05). Emitted by
    # BOTH matchers (aggregate Bug-8664, pocket Bug-8580) when an artifact's
    # materialised ROW POPULATION is not provably the one the query's own
    # compiled plan would produce. It is EXPLICITLY BUILD — not left to the
    # fail-open default, and NOT ineligible.
    #
    # The proof is over THIS CANDIDATE'S plan, not over the query: ``needed`` is
    # derived from the candidate's own grain and measure columns
    # (``aggregate_population.aggregate_needed_table_ids``), and the dominant
    # refusal is ``extra = plan - kept`` — relations the AGGREGATE joined and the
    # query did not. The matcher admits candidates whose grain is a SUPERSET of
    # the query's, so a refused candidate is typically BROADER than the query and
    # its extra grain dimensions are what drag the lossy relation in. An
    # aggregate built at exactly the query's grain — a candidate's grain comes
    # from the miss row's ``requested_grain``, which IS that grain — joins
    # exactly the query's relations and is provable WHEN its measure set does not
    # drag in a further relation. Under ``include_all_measures`` (the default)
    # the built aggregate holds EVERY measure, so a measure sourced across a
    # lossy edge can still leave it unprovable — bounded waste, never a wrong
    # number. Executed proof of the grain half:
    # query-router/tests/test_bug_8664_aggregate_join_population.py::
    # test_a_narrower_aggregate_at_the_query_grain_is_proven_where_the_broad_one_is_not
    #
    # Only two of the seven refusal paths are terminal (a cyclic component,
    # Bug-8637; an unresolvable anchor). Classifying the whole token INELIGIBLE
    # optimises for that minority and permanently starves the majority — the
    # Bug-8466 failure class. It also mislabels a genuine coverage gap, because
    # this gate runs BEFORE the measure gates: an artifact that fails population
    # AND lacks the query's measure reports only this code. A build costs one
    # CTAS plus its refresh cadence until cap eviction, and can never serve wrong
    # numbers because the same population gate runs again at serve time.
    #
    # Bug-8792 (fixed): this code is ALSO coverage-refuting — see
    # ``_COVERAGE_REFUTING_REASONS`` below. Classifying it BUILD was necessary
    # but not sufficient; the deterministic sweep additionally had to stop
    # counting the artifact the router refused as coverage for the shape it
    # refused it for.
    #
    # Distinguishing the sub-causes needs a producer-side token split in the
    # matcher (a sensitive-component-guard file) — escalated as Bug-8789. The
    # coverage rule below is deliberately correct for BOTH halves of that split,
    # so it does not depend on Bug-8789 landing.
    "join_population_mismatch": BUILD,
    # Bug-8789: split from join_population_mismatch. Emitted when a
    # candidate COULD satisfy the query if rebuilt at a narrower grain
    # (the five fixable sub-causes: stale binding, kept ⊄ plan,
    # legacy many_to_one, non-forest join plan, extra not loss-free).
    "population_plan_mismatch": BUILD,
    # Bug-8789: split from join_population_mismatch. Emitted when NO
    # aggregate can satisfy the query because of a model-level fault
    # (cyclic join component or unresolvable anchor table).
    "population_unprovable_model": INELIGIBLE,
    # --- REPAIR: an artifact exists but could not serve ---
    "stale": REPAIR,
    "stale_overdue": REPAIR,
    "freshness": REPAIR,
    "version_mismatch": REPAIR,
    # Lane 7 requested freshness (saved_result_legality): the artifact exists but
    # is older than the caller's MAX_AGE; a refresh serves it, a second aggregate
    # would be just as old.
    "max_age_exceeded": REPAIR,
    # The artifact's stored table is missing or its columns cannot be proven to
    # be the ones it was built with: rebuilding that artifact serves the query.
    "physical_identity_missing": REPAIR,
    "physical_schema_mismatch": REPAIR,
    "physical_schema_unproven": REPAIR,
    # Execution-time recovery (query-router api/routes.py): the admitted
    # aggregate was built against another target or source connection and is
    # sent back for a rebuild.
    "storage_binding_mismatch": REPAIR,
    # --- INELIGIBLE: an aggregate cannot serve this query as written ---
    "passthrough": INELIGIBLE,
    # Lane 7: an AS_OF instant no saved result can prove, or a MAX_AGE / AS_OF
    # request without its value. Building another saved result proves nothing
    # more; the query is answered from the source (or refused as unprovable).
    "as_of_unproven": INELIGIBLE,
    "as_of_unspecified": INELIGIBLE,
    "max_age_unspecified": INELIGIBLE,
    "query_only_measure": INELIGIBLE,
    "multi_table": INELIGIBLE,
    "unresolvable_where": INELIGIBLE,
    # Bug-10305: the query filters on a MEASURE at row level. No aggregate can
    # serve it at any grain — the rows the predicate selects are exactly what
    # pre-aggregation collapsed away — so building one would never turn this
    # miss into a hit. INELIGIBLE, like the unresolvable WHERE above.
    "filter_not_a_grain_dimension": INELIGIBLE,
    "unresolvable_order": INELIGIBLE,
    "quantile_proof_failed": INELIGIBLE,
    "time_period_non_additive": INELIGIBLE,
    "variant_anchor_unproven": INELIGIBLE,
    "period_variant_unproven": INELIGIBLE,
    "aggregate_metadata_unavailable": INELIGIBLE,
    # Late refusals of the matcher's chosen candidate (router.py). A second
    # aggregate stored on the same connection, holding the same security
    # columns, or rewritten by the same rewriter is refused the same way.
    "connection_behaviour_differs": INELIGIBLE,
    "rewrite_unsupported": INELIGIBLE,
    "not_rls_safe": INELIGIBLE,
    # Source-only gates (router.py): the matcher never ran because the model or
    # its aggregations are disabled, or the request is a detail-row (raw) route
    # an aggregate cannot serve. Deliberate source traffic, never build demand.
    "invalid_semantic_objects": INELIGIBLE,
    "model_disabled": INELIGIBLE,
    "aggregations_disabled": INELIGIBLE,
    "raw_detail_rows": INELIGIBLE,
    "row_security_raw_route": INELIGIBLE,
    # Execution-time recovery (query-router api/routes.py). The admitted
    # artifact was refreshed or re-bound between admission and execution: it
    # keeps serving, so the miss is neither build nor repair evidence. The
    # storing database overflowed where the source did not (constitution
    # 4.14): another aggregate on that database overflows the same way.
    "artifact_generation_changed": INELIGIBLE,
    "target_arithmetic_overflow": INELIGIBLE,
}

# ``persona_scope`` is classified CONDITIONALLY, which is why it is not in the
# table above.
#
# The router no longer emits it: aggregates are model objects without a persona
# (constitution 4.26). Miss rows recorded before that still carry it, from when
# the matcher skipped a candidate that belonged to a DIFFERENT persona — not
# because the query could not be accelerated. On its own it stays build
# evidence; when the skipped aggregate still exists it now serves every persona,
# and the analyzer's existing-coverage check keeps a second one from being
# built. Treating it as INELIGIBLE would refuse demand that may still be
# unserved (Fable R1 finding 3).
#
# But the stored reason is a FLATTENED join of every candidate's skip code, so
# candidate identity is lost. ``aggregate_skip:stale,persona_scope`` means one
# candidate was other-persona AND another was stale — and the stale one must
# have been persona-COMPATIBLE, because the persona gate runs before staleness
# is evaluated. The right remediation for that shape is to refresh the stale
# aggregate, not to build a second one (Fable R2 finding 3). So persona_scope
# only decides the class when no other code in the join says anything.
_CONDITIONAL_BUILD_REASONS = frozenset({"persona_scope"})

# Prefix the router uses when it joins several skip tokens into one reason
# string: ``aggregate_skip:grain_missing,stale``. A pocket's own refusal is
# stored as ``pocket_skip:<code>``; it is the pocket optimizer's evidence and
# establishes no aggregate class here.
_AGGREGATE_SKIP_PREFIX = "aggregate_skip:"
_POCKET_SKIP_PREFIX = "pocket_skip:"
# Older counted misses stored the router's coverage verdict without a code;
# the router now records ``no_aggregate`` for it.
_NO_AGGREGATE_REASON = "No active aggregate covers the requested grain and measures"


# ---------------------------------------------------------------------------
# F-009-11 / F-102-09 (Bug-8754) — prose refusals that are DELIBERATE, not gaps.
# ---------------------------------------------------------------------------
#
# The router falls back to source for reasons that are a deliberate choice, not
# "no artifact covers this shape": a ``force_route=source`` drill, a disabled
# model, or a model with aggregations turned off. Building an aggregate never
# helps any of them and pollutes optimizer demand with intentional source
# traffic — a live drill could BUY a table the user explicitly asked not to use.
#
# These are free-text RouteDecision reasons that can establish an exclusion.
#
# The router emits these at:
#   - router.py force_route=source guard  -> "force_route=source ..." prefix
#   - router.py model-disabled guard       -> "Model is disabled; ..."
#   - router.py aggregations-disabled guard -> "Aggregations are disabled ..."
#
# The two disabled guards and the row-security skip now also record a code
# (``model_disabled``, ``aggregations_disabled``, ``row_security_raw_route``),
# which the counted miss stores. The prose stays the route trace's ``reason``
# and is still recognised here for that trace and for misses stored before.
_PROSE_INELIGIBLE_PREFIXES = (
    "force_route=source",
)
_INVALID_OBJECT_REASON_PATTERN = r"^\s*Query references invalid semantic objects — routed to source \("
_RLS_AGGREGATE_SKIP_PATTERN = r"^\s*Row security active \(.*; aggregate matching skipped; "
# The codes whose gate bypasses pocket matching as well as aggregate matching.
_POCKET_EXCLUDED_CODES = (
    "model_disabled", "aggregations_disabled", "invalid_semantic_objects", "row_security_raw_route",
)
_POCKET_EXCLUDED_CODE_PATTERN = (
    r"^\s*aggregate_skip:(?:[^,]+,)*\s*(?:" + "|".join(_POCKET_EXCLUDED_CODES) + r")\s*(?:,|$)"
)
_POCKET_EXCLUDED_REASON_PATTERN = (
    f"(?:{_INVALID_OBJECT_REASON_PATTERN}|{_RLS_AGGREGATE_SKIP_PATTERN}pocket matching skipped; "
    f"|{_POCKET_EXCLUDED_CODE_PATTERN})"
)
_PROSE_INELIGIBLE_REASONS = frozenset({
    "Model is disabled; aggregate routing bypassed",
    "Aggregations are disabled for this model",
})


def _prose_is_ineligible(code: str) -> bool:
    """True for a known deliberate-source-fallback prose reason (F-009-11)."""
    if not code:
        return False
    if code in _PROSE_INELIGIBLE_REASONS:
        return True
    return any(code.startswith(prefix) for prefix in _PROSE_INELIGIBLE_PREFIXES)


# ---------------------------------------------------------------------------
# Bug-8792 — codes that REFUTE the optimizer's grain-subset coverage test.
# ---------------------------------------------------------------------------
#
# The optimizer's coverage gate (``miss_analyzer._is_served``) asks "is an
# existing artifact's grain a superset of this candidate's?" and treats yes as
# "already served". That conflates two different questions:
#
#   (1) does an artifact exist that is BROAD ENOUGH to roll up to this grain
#   (2) does an artifact exist that the router will actually SERVE this shape from
#
# For most reason codes (1) is a good proxy for (2). For the codes below it is
# provably WRONG, because the code can only be emitted by a candidate that has
# ALREADY passed the matcher's grain-coverage gate. Its presence on a miss row is
# therefore the router's own record that an artifact covering this grain was
# evaluated and REFUSED — so the very artifact the coverage gate is about to
# count is the one that did not serve.
#
# Admission criteria for this set (all three, or it does not belong here):
#
#   A. The producer emits the code only AFTER the grain-coverage gate passes, so
#      the refused artifact's grain necessarily covers ``requested_grain``.
#   B. An artifact built at EXACTLY the query's own grain can be servable where
#      the refused broader one was not — with executed proof, not reasoning.
#   C. Building at exactly the query's grain CONVERGES: the new artifact is an
#      equal-grain artifact next sweep, which this rule still counts as coverage,
#      so at most one build per (model, persona, grain) can ever result — even
#      when the refusal turns out to be terminal and the new artifact is refused
#      too. Without (C) a code here would produce a daily CTAS loop.
#
# ``join_population_mismatch`` satisfies all three: (A) gate order in
# ``aggregate_matcher.find_best_aggregate`` is persona -> version -> grain
# coverage -> select-dim coverage -> population proof; (B)
# ``query-router/tests/test_bug_8664_aggregate_join_population.py::
# test_a_narrower_aggregate_at_the_query_grain_is_proven_where_the_broad_one_is_not``;
# (C) ``create_aggregate`` persists the candidate's grain verbatim.
#
# It is deliberately the ONLY member. Other post-grain-gate codes
# (``select_dim_missing``, ``exact_grain_mismatch``, the quantile/period proofs)
# may or may not satisfy (B) — none has an executed proof today, and a code
# admitted here without one buys storage with no evidence it buys acceleration.
#
# The evidence must be RECENT, and the analyzer's own recency gate does not
# supply that. An earlier version of this rule assumed it did — the argument was
# "the analyzer only reaches the coverage gate for a pattern still missing this
# week, and a shape still missing this week is not being served by anything".
# Round-1 review falsified it with an executed counter-example: the recency gate
# bounds when the ROW last missed, while ``occurrence_count`` is a LIFETIME
# BUILD total, so a pattern can clear the weekly-RATE branch on months-old
# population refusals while every miss this week is a REPAIR miss against a
# broader artifact that will serve correctly the moment it refreshes. Refuting
# that artifact spends a CTAS plus its refresh cadence forever on evidence the
# model has outgrown. Hence ``since`` below: a refusal only refutes coverage
# while it is inside the same window the recency gate applies to the row.
_COVERAGE_REFUTING_REASONS = frozenset({
    "join_population_mismatch",
    "population_plan_mismatch",
})


def classified_reason_codes() -> frozenset[str]:
    """Every reason code this module classifies EXPLICITLY (Bug-8779).

    Excludes the unknown-code fallback. A parity test enumerates the producers'
    skip-reason vocabularies and asserts each value appears here, so a new code
    cannot silently inherit the fail-open ``BUILD`` default.
    """
    return frozenset(_REASON_CLASS) | _CONDITIONAL_BUILD_REASONS


def coverage_refuting_reason_codes() -> frozenset[str]:
    """Codes whose presence disproves a grain-superset coverage claim (Bug-8792).

    See ``_COVERAGE_REFUTING_REASONS`` for the admission criteria. Exposed so a
    producer/consumer parity test can assert every member is a code some matcher
    actually emits — a renamed producer token would otherwise silently disable
    the coverage rule with every test still green.

    Bug-8789: ``population_plan_mismatch`` is included — it satisfies all three
    admission criteria (the same analysis that admitted
    ``join_population_mismatch`` applies to the narrower-buildable subset of it).
    ``population_unprovable_model`` is intentionally EXCLUDED: criteria (B)
    requires an executed proof that building at the query's grain converges, and
    a model-level fault (cyclic component / unresolvable anchor) cannot be
    repaired by building a new aggregate — it would still fail the same gate.
    """
    return _COVERAGE_REFUTING_REASONS


def reason_refutes_broader_coverage(miss_reason: str | None) -> bool:
    """True when one stored ``miss_reason`` string carries a coverage-refuting code.

    The router joins several candidates' skip codes into one string, so this is a
    membership test over the split codes, not an equality test.
    """
    return any(
        code in _COVERAGE_REFUTING_REASONS
        for code in split_reason_codes(miss_reason)
    )


def reason_counts_refute_broader_coverage(
    reason_counts: list[dict] | None,
    fallback_reason: str | None,
    *,
    since: datetime | None = None,
) -> bool:
    """True when a miss row RECORDED a coverage-refuting refusal (Bug-8792).

    Reads the same two inputs as ``classify_reason_counts`` — the bounded
    per-reason history and the row's current ``miss_reason`` fallback — because
    the current reason is only the LAST event (the whole reason Bug-8071 added
    the history), and a shape can miss for a population refusal one day and a
    different cause the next.

    ``since`` bounds how OLD a recorded refusal may be and still speak for the
    model as it is today. Callers should pass the same window they gate recency
    on. Without it a months-old refusal keeps discounting an artifact whose only
    problem today is staleness, and the optimizer spends a CTAS plus its refresh
    cadence forever on evidence the model has outgrown (round-1 review of this
    fix, executed counter-example). An entry with no usable ``last_seen_at``
    cannot prove its own recency, so it does not refute.

    The ``fallback_reason`` leg is deliberately NOT windowed: it is the row's
    current reason, i.e. its most recent event by construction. That makes it a
    PRECONDITION on the caller — it must not call this with a row it has not
    already established is recent, or the window it passed is bypassed through
    this leg. ``miss_analyzer.find_miss_candidates`` establishes it explicitly
    with a per-ROW ``last_seen >= week_ago`` test; its group-level recency gate
    is NOT sufficient, because that one runs on the group's maximum
    ``last_seen_at`` and a months-old row can ride into a group kept alive by a
    different fingerprint at the same grain (round-2 review, executed
    counter-example).

    Fails SAFE in the directions that matter:

    * An entry evicted into a ``class_totals`` summary has lost its reason code.
      That entry cannot refute anything, so the row degrades to the ordinary
      grain-subset coverage test — the pre-Bug-8792 behaviour, never a build the
      evidence does not support.
    * A row written before the history column existed has no entries at all, so
      the ``fallback_reason`` decides, exactly as ``classify_reason_counts`` does.

    Unlike ``classify_reason_counts`` the fallback is consulted even when the
    history is non-empty. That is deliberate: this is a PRESENCE test, not a
    count split, so there is no double-counting to avoid, and the writer's
    follow-up UPDATE that merges the current reason into the history can fail
    independently of the upsert that set ``miss_reason`` (query_logger.py) —
    losing the most recent refusal would be the starve-the-user direction.
    """
    if isinstance(reason_counts, list):
        for entry in reason_counts:
            if not isinstance(entry, dict) or "reason" not in entry:
                continue
            try:
                count = int(entry.get("occurrence_count") or 0)
            except (TypeError, ValueError):
                continue
            if count <= 0:
                continue
            if not reason_refutes_broader_coverage(entry.get("reason")):
                continue
            if since is not None and not _entry_seen_since(entry, since):
                continue
            return True
    return reason_refutes_broader_coverage(fallback_reason)


def _entry_seen_since(entry: dict, since: datetime) -> bool:
    """Was this reason-history entry last observed at or after ``since``?

    ``_merge_miss_reason`` (query-router/src/logging/query_logger.py) writes an
    ISO ``last_seen_at`` on every tracked entry. An entry that lacks one, or
    whose value will not parse, cannot demonstrate its own recency and is
    treated as too old — the conservative direction, since the alternative is to
    spend storage on evidence of unknown age.
    """
    seen = _reason_timestamp(entry.get("last_seen_at"))
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    return seen is not None and seen >= since


def _reason_timestamp(value) -> datetime | None:
    try:
        seen = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return seen.replace(tzinfo=timezone.utc) if seen.tzinfo is None else seen


def split_reason_codes(miss_reason: str | None) -> list[str]:
    """Split a stored ``miss_reason`` into its individual codes.

    The router stores either a single reason or the joined form
    ``aggregate_skip:<code>,<code>`` produced when several candidates were each
    skipped for a different cause.
    """
    if not miss_reason:
        return []
    text = miss_reason.strip()
    if text.startswith(_AGGREGATE_SKIP_PREFIX):
        text = text[len(_AGGREGATE_SKIP_PREFIX):]
    return [part.strip() for part in text.split(",") if part.strip()]


def is_invalid_object_reason(reason: str | None) -> bool:
    """Recognize the historical verdict before interpreting any reason codes."""
    return isinstance(reason, str) and re.match(_INVALID_OBJECT_REASON_PATTERN, reason) is not None


def is_pocket_excluded_reason(reason: str | None) -> bool:
    """Recognize a verdict that bypassed pocket matching: its code, or the
    historical prose."""
    return isinstance(reason, str) and re.match(_POCKET_EXCLUDED_REASON_PATTERN, reason) is not None


def classify_reason(miss_reason: str | None) -> str:
    """Classify one stored ``miss_reason`` string into a remediation class.

    A joined reason is classified by its STRONGEST build signal: if any code in
    it says "nothing covers this shape", the miss is build evidence. Only when
    every code is REPAIR or INELIGIBLE does the miss stop counting toward a new
    aggregate — so the split can never suppress a genuine coverage gap, which is
    the failure mode that would cost a user their acceleration.

    Between REPAIR and INELIGIBLE, REPAIR wins: an existing-but-unservable
    artifact is actionable, and reporting it is more useful than reporting that
    some other candidate was structurally ineligible.

    ``persona_scope`` is conditional — see ``_CONDITIONAL_BUILD_REASONS``. It
    decides the class only when nothing else in the join does.
    """
    return _recorded_reason_class(miss_reason) or INELIGIBLE


def _recorded_reason_class(reason: str | None) -> str | None:
    if not isinstance(reason, str):
        return None
    reason = reason.strip()
    if (
        is_invalid_object_reason(reason)
        or re.match(_RLS_AGGREGATE_SKIP_PATTERN, reason)
        or _is_model_change_reason(reason)
        or _prose_is_ineligible(reason)
    ):
        return INELIGIBLE
    return _classify_codes(split_reason_codes(reason))


def _classify_codes(codes: list[str]) -> str | None:
    decisive = [_REASON_CLASS.get(code) for code in codes if code not in _CONDITIONAL_BUILD_REASONS]
    for reason_class in (BUILD, REPAIR, INELIGIBLE):
        if reason_class in decisive:
            return reason_class
    if codes and not decisive:
        return BUILD  # Only persona_scope was recorded.
    return None


def classify_reason_counts(
    reason_counts: list[dict] | None,
    fallback_reason: str | None,
    fallback_occurrences: int,
) -> dict[str, int]:
    """Split a miss row's occurrences across remediation classes.

    ``reason_counts`` is ``QueryMissLog.miss_reason_counts_json`` — the bounded
    per-reason history. When it is absent (a row last written before the column
    existed, or telemetry that failed to merge) the whole occurrence count is
    attributed using ``fallback_reason``, i.e. the row's current ``miss_reason``.
    That keeps a pre-upgrade row behaving exactly as it did before.

    Returns ``{BUILD: n, REPAIR: n, INELIGIBLE: n}`` summing to the row's
    occurrences (or to the recorded history's total when the two disagree —
    see below).
    """
    totals = {BUILD: 0, REPAIR: 0, INELIGIBLE: 0}
    if not reason_counts or not isinstance(reason_counts, list):
        totals[classify_reason(fallback_reason)] = max(0, int(fallback_occurrences or 0))
        return totals

    recorded = 0
    for entry in reason_counts:
        if not isinstance(entry, dict):
            continue
        class_totals = entry.get("class_totals")
        if isinstance(class_totals, dict):
            for reason_class in (BUILD, REPAIR, INELIGIBLE):
                try:
                    count = int(class_totals.get(reason_class) or 0)
                except (TypeError, ValueError):
                    continue
                if count > 0:
                    totals[reason_class] += count
                    recorded += count
            continue
        try:
            count = int(entry.get("occurrence_count") or 0)
        except (TypeError, ValueError):
            continue
        if count <= 0:
            continue
        totals[classify_reason(entry.get("reason"))] += count
        recorded += count

    if recorded == 0:
        totals[classify_reason(fallback_reason)] = max(0, int(fallback_occurrences or 0))
        return totals

    # New writers preserve bounded evictions in a class-total summary. A
    # shortfall can still exist on rows written by the earlier implementation;
    # retain its compatibility fallback until those rows receive another event
    # and the producer folds the shortfall into the prior reason's class.
    shortfall = max(0, int(fallback_occurrences or 0) - recorded)
    if shortfall:
        totals[classify_reason(fallback_reason)] += shortfall
    return totals


def dated_build_reason_evidence(reason_counts: list[dict] | None):
    """Yield count and dates for separately dated build reasons in a mixed row.

    A compacted class total, blank reason, or legacy shortfall has no reliable
    build provenance or dates.
    """
    if not isinstance(reason_counts, list):
        return
    for entry in reason_counts:
        if not isinstance(entry, dict) or "class_totals" in entry:
            continue
        reason = entry.get("reason")
        if classify_reason(reason) != BUILD:
            continue
        try:
            count = int(entry.get("occurrence_count") or 0)
        except (TypeError, ValueError):
            continue
        first = _reason_timestamp(entry.get("first_seen_at"))
        last = _reason_timestamp(entry.get("last_seen_at"))
        if count > 0 and last is not None:
            yield count, first, last


def legacy_runs_prove_build(reason_counts: list[dict] | None, total: int, runs: int) -> bool:
    """A trace-less cohort can be valued when every counted reason proves BUILD.

    The caller supplies the cohort's run count across all its valuation
    contexts. A mixed histogram records how many misses were BUILD, but does
    not identify their execution times, costs, or contexts.
    """
    if not reason_counts or not 0 < runs <= total:
        return False
    evidence = list(dated_build_reason_evidence(reason_counts))
    return len(evidence) == len(reason_counts) and sum(count for count, _, _ in evidence) == total


def classify_execution_reason(
    bind_detail: dict | None,
    route_detail: dict | None,
) -> str | None:
    """Require an affirmative counted verdict for execution-level BUILD credit.

    Historical route details can establish exclusions or repairs. Matcher
    codes refine the verdict when the stored counted reason was a coverage gap.
    """
    bind = bind_detail if isinstance(bind_detail, dict) else {}
    route = route_detail if isinstance(route_detail, dict) else {}
    reason = route.get("reason")
    if (
        bind.get("uses_invalid_objects") is True
        or bind.get("counted_miss") is False
        or (isinstance(reason, str) and (
            is_invalid_object_reason(reason)
            or re.match(_RLS_AGGREGATE_SKIP_PATTERN, reason)
            or _prose_is_ineligible(reason)
        ))
    ):
        return INELIGIBLE
    skips = route.get("aggregate_skipped_reasons")
    matcher_class = (
        _classify_codes(skips)
        if isinstance(skips, list) and all(isinstance(code, str) for code in skips)
        else None
    )
    counted_reason = bind.get("counted_miss_reason")
    if bind.get("counted_miss") is True and isinstance(counted_reason, str):
        counted_class = _recorded_reason_class(counted_reason)
        if counted_reason == _NO_AGGREGATE_REASON or counted_reason.startswith(
            _NO_AGGREGATE_REASON + " (filter column missing: "
        ):
            counted_class = BUILD
        # A pocket's refusal wins the stored reason, but says nothing about the
        # aggregates: the matcher recorded their own codes beside it.
        if (counted_class == BUILD and skips) or counted_reason.startswith(_POCKET_SKIP_PREFIX):
            return matcher_class
        if counted_class is not None:
            return counted_class
    if matcher_class in (REPAIR, INELIGIBLE):
        return matcher_class
    return None


def execution_trace_sql(stage: str, *fields: str):
    """Project the requested fields of the latest trace for a QueryLog row."""
    from sqlalchemy import Text, cast, func, select
    from shared.db.models import QueryLog, RouteLog

    detail = func.jsonb_build_object(
        *(part for field in fields for part in (cast(field, Text), RouteLog.detail[field])),
        type_=RouteLog.detail.type,
    )
    return (
        select(detail)
        .where(RouteLog.query_log_id == QueryLog.id, RouteLog.route_stage == stage)
        .order_by(RouteLog.created_at.desc(), RouteLog.id.desc())
        .limit(1)
        .correlate(QueryLog)
        .scalar_subquery()
    )


def execution_route_trace_sql():
    return execution_trace_sql("route", "reason", "aggregate_skipped_reasons")


def model_change_reason(miss_reason: str | None) -> str:
    """Annotate a proven affected query without discarding its current cause."""
    codes = [code for code in split_reason_codes(miss_reason)
             if code != MODEL_CHANGE_AFFECTING_QUERY]
    return _AGGREGATE_SKIP_PREFIX + ",".join([MODEL_CHANGE_AFFECTING_QUERY, *codes])


def _is_model_change_reason(reason) -> bool:
    if not isinstance(reason, str):
        return False
    text = reason.strip()
    return text == MODEL_CHANGE_AFFECTING_QUERY or (
        text.startswith(_AGGREGATE_SKIP_PREFIX)
        and MODEL_CHANGE_AFFECTING_QUERY in split_reason_codes(text)
    )


def miss_excluded_from_optimization(reason_counts, fallback_reason) -> bool:
    """Whole-query exclusion, independent of older BUILD occurrence totals."""
    if _is_model_change_reason(fallback_reason):
        return True
    for entry in reason_counts if isinstance(reason_counts, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("reason"), str):
            continue
        try:
            count = int(entry.get("occurrence_count") or 0)
        except (TypeError, ValueError):
            continue
        if count > 0 and _is_model_change_reason(entry["reason"]):
            return True
    return False


def miss_excluded_from_optimization_sql(reason_counts_column, current_reason_column):
    """The same exclusion for the PostgreSQL metadata demand-selection owner."""
    import json
    from sqlalchemy import cast, func, or_
    from sqlalchemy.dialects.postgresql import JSONPATH

    pattern = (r"^\s*(?:" + MODEL_CHANGE_AFFECTING_QUERY + r"\s*$|aggregate_skip:"
               + r"(?:[^,]+,)*\s*" + MODEL_CHANGE_AFFECTING_QUERY + r"\s*(?:,|$))")
    path = '$[*] ? (@.occurrence_count > 0 && @.reason like_regex ' + json.dumps(pattern) + ')'
    return or_(
        func.coalesce(current_reason_column.bool_op("~")(pattern), False),
        func.coalesce(reason_counts_column.bool_op("@?")(cast(path, JSONPATH)), False),
    )


def pocket_excluded_history_sql():
    """Invalid objects, or a code or legacy RLS verdict that both matchers were bypassed."""
    return _excluded_execution_sql(_POCKET_EXCLUDED_REASON_PATTERN)


def aggregate_excluded_history_sql():
    """Invalid objects or a legacy RLS verdict that aggregate matching was skipped."""
    return _excluded_execution_sql(f"(?:{_INVALID_OBJECT_REASON_PATTERN}|{_RLS_AGGREGATE_SKIP_PATTERN})")


def _excluded_execution_sql(reason_pattern):
    from sqlalchemy import and_, or_, select
    from shared.db.models import QueryLog, RouteLog

    return select(RouteLog.id).where(
        RouteLog.query_log_id == QueryLog.id,
        or_(
            and_(RouteLog.route_stage == "bind", or_(
                RouteLog.detail["uses_invalid_objects"].as_boolean().is_(True),
                RouteLog.detail["counted_miss_reason"].as_string().bool_op("~")(reason_pattern),
            )),
            and_(RouteLog.route_stage == "route",
                 RouteLog.detail["reason"].as_string().bool_op("~")(reason_pattern)),
        ),
    ).correlate_except(RouteLog).exists()


def current_demand_history_sql():
    """History eligible for demand readers, using the miss owner's observations.

    Accepted observations carry their owning miss's existing period start,
    so delayed writes count without admitting an excluded prior period.
    Legacy observations use the persona-specific timestamp boundary instead.
    Callers keep their existing route, status, window and missing-shape rules.
    """
    from sqlalchemy import DateTime, and_, or_, select
    from shared.db.models import QueryLog, QueryMissLog, RouteLog

    uncounted = select(RouteLog.id).where(
        RouteLog.query_log_id == QueryLog.id,
        RouteLog.route_stage == "bind",
        RouteLog.detail["counted_miss"].as_boolean().is_(False),
    ).correlate_except(RouteLog).exists()
    recorded_period = RouteLog.detail["demand_period_start"].as_string()
    has_period = select(RouteLog.id).where(
        RouteLog.query_log_id == QueryLog.id,
        RouteLog.route_stage == "bind",
        recorded_period.is_not(None),
    ).correlate_except(RouteLog).exists()
    current_period = select(RouteLog.id).join(QueryMissLog, and_(
        QueryMissLog.model_id == QueryLog.model_id,
        QueryMissLog.query_fingerprint == QueryLog.query_fingerprint,
        QueryMissLog.persona_id.is_not_distinct_from(QueryLog.persona_id),
    )).where(
        RouteLog.query_log_id == QueryLog.id,
        RouteLog.route_stage == "bind",
        RouteLog.detail["counted_miss"].as_boolean().is_(True),
        recorded_period.cast(DateTime(timezone=True)) == QueryMissLog.first_seen_at,
    ).correlate_except(RouteLog, QueryMissLog).exists()
    prior_period = select(QueryMissLog.id).where(
        QueryMissLog.model_id == QueryLog.model_id,
        QueryMissLog.query_fingerprint == QueryLog.query_fingerprint,
        QueryMissLog.persona_id.is_not_distinct_from(QueryLog.persona_id),
        QueryLog.created_at < QueryMissLog.first_seen_at,
    ).correlate_except(QueryMissLog).exists()
    return and_(~uncounted, or_(current_period, and_(~has_period, ~prior_period)))

# Bug-8071: cap on distinct reasons tracked per miss row. Reason codes come from
# the closed ``AggregateSkipReason`` vocabulary, but the joined
# ``aggregate_skip:a,b`` form makes the stored string's cardinality
# combinatorial, so the list is bounded like ``predicate_variants_json`` is.
MAX_MISS_REASONS = 20
_MISS_REASON_CLASSES = (BUILD, REPAIR, INELIGIBLE)


def _reason_summary_entry(
    totals: dict[str, int],
    first_seen_at: str,
    last_seen_at: str,
) -> dict:
    clean = {key: max(0, int(totals.get(key, 0))) for key in _MISS_REASON_CLASSES}
    return {
        "class_totals": clean,
        "occurrence_count": sum(clean.values()),
        "first_seen_at": first_seen_at,
        "last_seen_at": last_seen_at,
    }


def merge_miss_reason(
    existing: list | None,
    reason: str | None,
    now: datetime,
    *,
    legacy_reason: str | None = None,
    legacy_occurrence_count: int = 0,
    legacy_first_seen_at: datetime | str | None = None,
) -> list[dict]:
    """Accumulate a per-reason history on a miss row (Bug-8071).

    ``reason=None`` preserves/folds existing counts without inventing a new
    occurrence, for publication-time optimization annotations.

    A QueryMissLog row is a rollup whose conflict-update OVERWRITES
    ``miss_reason``, so the row remembered only the last event: a pattern that
    missed 400 times for a missing grain and 3 times because the aggregate was
    stale read as "stale". A modeller could not prove why a query kept missing,
    and the optimizer could not tell an absent aggregate from an unservable one.

    Keeps ``{reason, occurrence_count, first_seen_at, last_seen_at}`` per
    distinct reason string. Bounded (least-recently-seen evicted first) so a
    combinatorial joined reason cannot grow the row without limit. Evicted
    entries are folded into a class-total summary, preserving the optimizer's
    build/repair/ineligible evidence exactly.

    ``legacy_*`` describes the row before this event. It initializes history
    for rows created before the histogram column existed and preserves any
    shortfall left by the old eviction logic without reclassifying it as the
    new reason.
    """
    reasons: list[dict] = []
    class_totals = {key: 0 for key in _MISS_REASON_CLASSES}
    summary_first = ""
    summary_last = ""
    recorded = 0
    for entry in existing or []:
        if not isinstance(entry, dict):
            continue
        entry_totals = entry.get("class_totals")
        if isinstance(entry_totals, dict):
            for key in _MISS_REASON_CLASSES:
                try:
                    count = max(0, int(entry_totals.get(key, 0)))
                except (TypeError, ValueError):
                    count = 0
                class_totals[key] += count
                recorded += count
            summary_first = min(
                filter(None, [summary_first, str(entry.get("first_seen_at") or "")]),
                default="",
            )
            summary_last = max(summary_last, str(entry.get("last_seen_at") or ""))
            continue
        if "reason" not in entry:
            continue
        reasons.append(dict(entry))
        try:
            recorded += max(0, int(entry.get("occurrence_count", 0)))
        except (TypeError, ValueError):
            pass

    iso_now = now.isoformat()
    legacy_count = max(0, int(legacy_occurrence_count or 0))
    legacy_shortfall = max(0, legacy_count - recorded)
    if legacy_shortfall and legacy_reason:
        class_totals[classify_reason(legacy_reason)] += legacy_shortfall
        legacy_first = (
            legacy_first_seen_at.isoformat()
            if isinstance(legacy_first_seen_at, datetime)
            else str(legacy_first_seen_at or iso_now)
        )
        summary_first = min(filter(None, [summary_first, legacy_first]), default=legacy_first)
        summary_last = max(summary_last, iso_now)

    matched = False
    for entry in reasons:
        if reason is not None and entry.get("reason") == reason:
            entry["occurrence_count"] = int(entry.get("occurrence_count", 0)) + 1
            entry["last_seen_at"] = max(entry.get("last_seen_at") or iso_now, iso_now)
            matched = True
            break
    if reason is not None and not matched:
        reasons.append({
            "reason": reason,
            "occurrence_count": 1,
            "first_seen_at": iso_now,
            "last_seen_at": iso_now,
        })

    has_summary = any(class_totals.values())
    reason_slots = MAX_MISS_REASONS - (1 if has_summary else 0)
    if len(reasons) > reason_slots:
        reasons.sort(key=lambda x: x.get("last_seen_at", ""), reverse=True)
        if not has_summary:
            reason_slots = MAX_MISS_REASONS - 1
        evicted = reasons[reason_slots:]
        reasons = reasons[:reason_slots]
        for entry in evicted:
            try:
                count = max(0, int(entry.get("occurrence_count", 0)))
            except (TypeError, ValueError):
                count = 0
            class_totals[classify_reason(entry.get("reason"))] += count
            summary_first = min(
                filter(None, [summary_first, str(entry.get("first_seen_at") or "")]),
                default=summary_first,
            )
            summary_last = max(summary_last, str(entry.get("last_seen_at") or ""))

    if any(class_totals.values()):
        reasons.append(_reason_summary_entry(
            class_totals,
            summary_first or iso_now,
            summary_last or iso_now,
        ))
    return reasons
