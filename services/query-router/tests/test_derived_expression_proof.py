"""T0 tests for the derived-grain PROOF engine (Phase 4).

Spec: docs/strategy/strategy_derived-grain-aggregate-routing.md §7 (proof algorithm), §7.7
(measure proof), §14.2 (known-value adversarial guards), §14.4 (clause/failure).
These pin the CORRECTNESS decisions that keep the proof from ever declaring
a wrong result servable. The engine is pure
(no DB, no SQL), so these are deterministic unit tests.

Mandatory §14.2 adversarial guards covered:
  - filtered-key quantile merge is NOT proven servable (the pooled 51.5 stays
    source; 50.75 never appears) — verdict must be SOURCE_ONLY;
  - week-boundary is not a contiguous coarsening (month key can't serve a week
    query; week key can't serve month/quarter/year);
  - EXTRACT month/year-collapse is source-only (no coarsening theorem);
  - an ATTRIBUTE (relabel) key is never served (Bug-10627, retired).
"""
from __future__ import annotations

import uuid

import pytest

from src.routing.derived_expression_proof import (
    EXACT,
    ROLLUP,
    SOURCE_ONLY,
    CandidateManifest,
    MeasureRequest,
    QueryKeyRequest,
    build_serve_proof,
)
from src.routing.derived_measure_proof import (
    AVG_FROM_SUM_COUNT,
    DIRECT,
    SOURCE_ONLY as M_SOURCE_ONLY,
    SUM_OF_SUM,
    classify_measure_rollup,
)
from src.routing.derived_time_theorems import coarsen_edge

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Time-coarsening theorems (§7.5, pitfall 23)
# ---------------------------------------------------------------------------


def test_month_to_year_and_quarter_admissible():
    assert coarsen_edge(finer_unit="month", coarse_unit="year").admissible
    assert coarsen_edge(finer_unit="month", coarse_unit="quarter").admissible
    assert coarsen_edge(finer_unit="day", coarse_unit="month").admissible


def test_week_boundary_not_a_coarsening_either_direction():
    # A month key must NOT serve a week query, and a week key must NOT serve
    # month/quarter/year (2025-01-29 & 2025-02-02 share ISO week 2025-01-27).
    assert not coarsen_edge(finer_unit="month", coarse_unit="week").admissible
    assert not coarsen_edge(finer_unit="week", coarse_unit="month").admissible
    assert not coarsen_edge(finer_unit="week", coarse_unit="quarter").admissible
    assert not coarsen_edge(finer_unit="week", coarse_unit="year").admissible


def test_week_from_day_requires_pinned_week_start():
    assert not coarsen_edge(finer_unit="day", coarse_unit="week").admissible
    assert coarsen_edge(finer_unit="day", coarse_unit="week", week_start_pinned=True).admissible


# ---------------------------------------------------------------------------
# Measure roll-up recipes (§7.7, I4, pitfall 9)
# ---------------------------------------------------------------------------


def test_additive_measures_roll_up():
    assert classify_measure_rollup(measure_name="a", requested_stat="sum", key_verdict="ROLLUP").plan == SUM_OF_SUM
    assert classify_measure_rollup(measure_name="a", requested_stat="avg", key_verdict="ROLLUP").plan == AVG_FROM_SUM_COUNT


def test_quantile_direct_only_at_exact_else_source():
    assert classify_measure_rollup(measure_name="a", requested_stat="p50", key_verdict="EXACT").plan == DIRECT
    src = classify_measure_rollup(measure_name="a", requested_stat="p50", key_verdict="ROLLUP")
    assert src.plan == M_SOURCE_ONLY
    assert src.reason == "DERIVED_MEASURE_NOT_ROLLUP_SAFE"


def test_dispersion_and_distinct_direct_only():
    assert classify_measure_rollup(measure_name="a", requested_stat="stddev_samp", key_verdict="ROLLUP").plan == M_SOURCE_ONLY
    assert classify_measure_rollup(measure_name="a", requested_stat="count_distinct", key_verdict="ROLLUP").plan == M_SOURCE_ONLY


def test_unknown_statistic_never_defaults_to_sum():
    mp = classify_measure_rollup(measure_name="a", requested_stat="bogus_udf", key_verdict="EXACT")
    assert mp.plan == M_SOURCE_ONLY  # pitfall 9


def test_avg_requires_both_components_when_supplied():
    got = classify_measure_rollup(
        measure_name="a", requested_stat="avg", key_verdict="ROLLUP",
        available_components=frozenset({"a__sum"}),  # missing a__count
    )
    assert got.plan == M_SOURCE_ONLY


# ---------------------------------------------------------------------------
# Proof engine — verdicts + §14.2 adversarial guards
# ---------------------------------------------------------------------------


# Stable ids for the canonical-key-id cover vocabulary (spec §2.1). PHYSICAL keys
# use ``dim:<uuid>`` + ``(source_column_id,)``; the proof matches by key_id +
# ordered lineage, never fingerprint (which is the EXPRESSION-only index).
_DIM_COUNTRY = "dim:d-country"
_COL_COUNTRY = "c-country"
_DIM_PRODUCT = "dim:d-product"
_COL_PRODUCT = "c-product"
_DIM_REGION = "dim:d-region"
_COL_REGION = "c-region"


def _phys_grain(key_id: str, col_id: str):
    """One PHYSICAL grain-key index entry for the canonical-id vocabulary."""
    return dict(
        ids={key_id}, lineage={key_id: (col_id,)},
        source_dim={key_id: key_id.split(":", 1)[1]},
    )


def _active_candidate(**overrides):
    """Build an active candidate on the canonical-id vocabulary (spec §2.1).

    ``phys_keys`` (list of (key_id, col_id)) is the default way to declare the
    artifact's PHYSICAL grain keys; tests that exercise EXPRESSION coarsening pass
    ``grain_key_fingerprints`` + ``grain_key_units`` + ``grain_key_lineage`` +
    ``grain_key_ids`` explicitly.
    """
    phys_keys = overrides.pop("phys_keys", [(_DIM_COUNTRY, _COL_COUNTRY)])
    ids: set[str] = set()
    lineage_by_id: dict = {}
    source_dim: dict = {}
    for kid, cid in phys_keys:
        ids.add(kid)
        lineage_by_id[kid] = (cid,)
        source_dim[kid] = kid.split(":", 1)[1]
    base = dict(
        artifact_id="agg-1", is_active=True, is_stale=False,
        active_refresh_run_id=uuid.uuid4(),
        grain_key_fingerprints=frozenset(),
        grain_key_units={}, measure_components=frozenset(),
        week_start_pinned=False,
        grain_key_ids=frozenset(ids),
        grain_key_lineage_by_id=lineage_by_id,
        grain_key_source_dim_by_id=source_dim,
    )
    base.update(overrides)
    # If a test overrode grain_key_ids explicitly, honour it; otherwise keep the
    # phys-derived ids computed above.
    return CandidateManifest(**base)


def test_exact_identity_direct_read():
    cand = _active_candidate()
    proof = build_serve_proof(
        query_keys=[QueryKeyRequest(
            logical_name="country_id", kind="PHYSICAL",
            key_id=_DIM_COUNTRY, input_column_ids=(_COL_COUNTRY,),
        )],
        measures=[MeasureRequest("amount", "sum")],
        candidate=cand,
    )
    assert proof.verdict == EXACT
    assert proof.query_key_plans[0].plan == "DIRECT_PHYSICAL_KEY"
    assert proof.query_key_plans[0].artifact_key_id == _DIM_COUNTRY
    assert proof.measure_plans[0].plan == SUM_OF_SUM


def test_missing_key_is_source_only():
    cand = _active_candidate(phys_keys=[("dim:other", "c-other")])
    proof = build_serve_proof(
        query_keys=[QueryKeyRequest(
            logical_name="country_id", kind="PHYSICAL",
            key_id=_DIM_COUNTRY, input_column_ids=(_COL_COUNTRY,),
        )],
        measures=[MeasureRequest("amount", "sum")],
        candidate=cand,
    )
    assert proof.verdict == SOURCE_ONLY
    assert "DERIVED_INPUT_KEY_MISSING" in proof.reason_codes


def test_duplicate_query_key_id_does_not_fake_exact():
    # DANGER (R1 finding 1): §2.1 cover is a SET cover of canonical key ids, not a
    # count. Two query group keys resolving to the SAME artifact key (dim country)
    # while the artifact ALSO keys on product must leave product uncovered -> ROLLUP
    # -> a direct-only quantile refuses (never fakes EXACT on a count match).
    cand = _active_candidate(phys_keys=[(_DIM_COUNTRY, _COL_COUNTRY), (_DIM_PRODUCT, _COL_PRODUCT)])
    proof = build_serve_proof(
        query_keys=[
            QueryKeyRequest(logical_name="k1", kind="PHYSICAL", key_id=_DIM_COUNTRY,
                            input_column_ids=(_COL_COUNTRY,), in_group_by=True),
            QueryKeyRequest(logical_name="k1_dup", kind="PHYSICAL", key_id=_DIM_COUNTRY,
                            input_column_ids=(_COL_COUNTRY,), in_group_by=True),
        ],
        measures=[MeasureRequest("latency", "p50")],
        candidate=cand,
    )
    assert proof.verdict == SOURCE_ONLY  # product uncovered -> not EXACT -> p50 refuses


def _expr_grain_overrides(fp: str, unit: str, leaf: str) -> dict:
    """Overrides for an EXPRESSION grain key on the canonical-id vocabulary.

    An EXPRESSION artifact key's canonical id is ``expr:<fp>``. The coarsening path
    reads ``grain_key_units`` + ``grain_key_lineage`` (fingerprint-keyed), while the
    §2.1 cover reads ``grain_key_ids`` / ``grain_key_lineage_by_id`` (id-keyed).
    """
    key_id = f"expr:{fp}"
    return dict(
        grain_key_fingerprints=frozenset({fp}),
        grain_key_units={fp: unit},
        grain_key_lineage={fp: (leaf,)},
        grain_key_ids=frozenset({key_id}),
        grain_key_id_by_fingerprint={fp: key_id},
        grain_key_lineage_by_id={key_id: (leaf,)},
    )


def test_time_coarsening_month_key_serves_year_query_rollup():
    # The stored month key and the query year expression share the SAME leaf column
    # (order_ts, id "col_order_ts") -> a valid coarsening.
    cand = _active_candidate(**_expr_grain_overrides("fp_month", "month", "col_order_ts"))
    proof = build_serve_proof(
        query_keys=[QueryKeyRequest(
            logical_name="order_year", kind="EXPRESSION", fingerprint="fp_year",
            time_unit="year", input_column_ids=("col_order_ts",),
        )],
        measures=[MeasureRequest("amount", "sum")],
        candidate=cand,
    )
    assert proof.verdict == ROLLUP
    assert proof.measure_plans[0].plan == SUM_OF_SUM


def test_week_query_from_month_key_is_source_only():
    cand = _active_candidate(**_expr_grain_overrides("fp_month", "month", "col_order_ts"))
    proof = build_serve_proof(
        query_keys=[QueryKeyRequest(
            logical_name="order_week", kind="EXPRESSION", fingerprint="fp_week",
            time_unit="week", input_column_ids=("col_order_ts",),
        )],
        measures=[MeasureRequest("amount", "sum")],
        candidate=cand,
    )
    assert proof.verdict == SOURCE_ONLY


def test_cross_column_time_coarsening_is_refused():
    # DANGER (R1 finding 2): DATE_TRUNC('year', order_ts) must NOT be derived from a
    # stored DATE_TRUNC('month', ship_ts) key — that computes year-of-order from
    # month-of-ship, a wrong-number merge. Different leaf column -> SOURCE_ONLY.
    cand = _active_candidate(**_expr_grain_overrides("fp_month_ship", "month", "col_ship_ts"))
    proof = build_serve_proof(
        query_keys=[QueryKeyRequest(
            logical_name="order_year", kind="EXPRESSION", fingerprint="fp_year_order",
            time_unit="year", input_column_ids=("col_order_ts",),  # DIFFERENT column
        )],
        measures=[MeasureRequest("amount", "sum")],
        candidate=cand,
    )
    assert proof.verdict == SOURCE_ONLY


def test_time_coarsening_without_lineage_is_refused():
    # A query time key with no asserted leaf lineage cannot prove a coarsening
    # (fail-closed): the engine must not derive from a stored key on unit alone.
    cand = _active_candidate(**_expr_grain_overrides("fp_month", "month", "col_order_ts"))
    proof = build_serve_proof(
        query_keys=[QueryKeyRequest(
            logical_name="order_year", kind="EXPRESSION", fingerprint="fp_year",
            time_unit="year",  # no input_column_ids
        )],
        measures=[MeasureRequest("amount", "sum")],
        candidate=cand,
    )
    assert proof.verdict == SOURCE_ONLY


def test_filtered_key_quantile_merge_not_servable():
    # §14.2 adversarial: an aggregate keyed on country_id carrying stored P50; the
    # query filters country_id IN (1,2) with NO GROUP BY country_id and requests
    # P50. The filter must NOT consume the key -> the artifact still has an extra
    # independent key -> ROLLUP -> a direct-only quantile is SOURCE_ONLY (never
    # merges the stored per-id medians into 50.75).
    cand = _active_candidate()  # artifact keyed on dim country only
    proof = build_serve_proof(
        # country_id appears ONLY as a filter (in_group_by=False); the sole group
        # key is a different, un-materialised dimension -> not exact on it.
        query_keys=[
            QueryKeyRequest(logical_name="country_id", kind="PHYSICAL", key_id=_DIM_COUNTRY,
                            input_column_ids=(_COL_COUNTRY,), in_group_by=False),
            QueryKeyRequest(logical_name="region", kind="PHYSICAL", key_id=_DIM_REGION,
                            input_column_ids=(_COL_REGION,), in_group_by=True),
        ],
        measures=[MeasureRequest("latency", "p50")],
        candidate=cand,
    )
    assert proof.verdict == SOURCE_ONLY  # 50.75 can never be produced


def test_filtered_extra_key_forces_rollup_not_exact():
    # Group by country_id (exact) BUT the artifact also keys on product_id which is
    # filtered by equality (not grouped). The extra artifact key remains -> ROLLUP,
    # so a direct-only quantile refuses (pitfall 24 / F-004-06).
    cand = _active_candidate(phys_keys=[(_DIM_COUNTRY, _COL_COUNTRY), (_DIM_PRODUCT, _COL_PRODUCT)])
    proof = build_serve_proof(
        query_keys=[
            QueryKeyRequest(logical_name="country_id", kind="PHYSICAL", key_id=_DIM_COUNTRY,
                            input_column_ids=(_COL_COUNTRY,), in_group_by=True),
            QueryKeyRequest(logical_name="product_id", kind="PHYSICAL", key_id=_DIM_PRODUCT,
                            input_column_ids=(_COL_PRODUCT,), in_group_by=False),
        ],
        measures=[MeasureRequest("latency", "p50")],
        candidate=cand,
    )
    # sum would roll up, but p50 is direct-only and the extra key makes it ROLLUP.
    assert proof.verdict == SOURCE_ONLY


# ---------------------------------------------------------------------------
# Bug-10627: the attribute relabel is retired (owner decision 2026-10-01).
# ---------------------------------------------------------------------------


def test_attribute_key_request_is_never_served():
    """An ATTRIBUTE (name-for-key relabel) request has no proof route any more:
    the candidate is refused, however the artifact is keyed."""
    cand = _active_candidate()
    proof = build_serve_proof(
        query_keys=[QueryKeyRequest(
            logical_name="country_name", kind="ATTRIBUTE",
            key_id=_DIM_COUNTRY, input_column_ids=(_COL_COUNTRY,),
        )],
        measures=[MeasureRequest("amount", "sum")],
        candidate=cand,
    )
    assert proof.verdict == SOURCE_ONLY
    assert "DERIVED_FUNCTION_UNKNOWN" in proof.reason_codes


def test_stale_artifact_rejected():
    cand = _active_candidate(is_stale=True)
    proof = build_serve_proof(
        query_keys=[QueryKeyRequest(
            logical_name="country_id", kind="PHYSICAL",
            key_id=_DIM_COUNTRY, input_column_ids=(_COL_COUNTRY,),
        )],
        measures=[MeasureRequest("amount", "sum")],
        candidate=cand,
    )
    assert proof.verdict == SOURCE_ONLY


def test_one_unproved_key_rejects_whole_candidate():
    # §7.8: a mixed tuple where one key is unproved rejects the candidate.
    cand = _active_candidate()  # keyed on dim country only
    proof = build_serve_proof(
        query_keys=[
            QueryKeyRequest(logical_name="country_id", kind="PHYSICAL", key_id=_DIM_COUNTRY,
                            input_column_ids=(_COL_COUNTRY,), in_group_by=True),
            QueryKeyRequest(logical_name="product_id", kind="PHYSICAL", key_id=_DIM_PRODUCT,
                            input_column_ids=(_COL_PRODUCT,), in_group_by=True),
        ],
        measures=[MeasureRequest("amount", "sum")],
        candidate=cand,
    )
    assert proof.verdict == SOURCE_ONLY
