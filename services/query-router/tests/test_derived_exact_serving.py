"""T0/T1 tests for Phase-5 derived-grain LIVE EXACT serving.

Spec: docs/strategy/strategy_derived-grain-aggregate-routing.md §16 Phase 5 (rollout stage
5), §8.2 (exact direct read), §14.2 (known-value + adversarial cases).

Phase 5 serves ONLY the EXACT verdict of stage 5: exact expression-key identity
(project the built physical key). The stage-4 strict-bijection relabel is retired
(owner decision 2026-10-01, Bug-10627). A ROLLUP / SOURCE_ONLY verdict, a
near-miss, or the flag OFF -> route to SOURCE, NEVER a derived read. These tests
assert:
  - the exact rewrite emits a direct read (no GROUP BY, no outer aggregate wrap,
    projects the physical key for an expression identity, reads the measure
    component column directly);
  - every adversarial near-miss yields NO exact serve;
  - the serving adapter builds real CandidateManifest lineage from a manifest.
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlglot

from label_ids import label_id

from shared.config import resolver
from shared.saved_result_legality import FreshnessMode, LegalityReason, RequestedFreshness
from src.ir.logical_query import BoundMeasurePredicate, LogicalFilter
from src.rewrite.derived_exact import (
    AggregateRewriteUnsupported,
    rewrite_for_derived_exact,
)
from src.routing.derived_expression_proof import (
    DIRECT_EXPRESSION_KEY,
    EXACT,
    ROLLUP,
    SOURCE_ONLY,
    CandidateManifest,
    DerivedKeyPlan,
    DerivedServeProof,
    MeasureRequest,
    QueryKeyRequest,
    build_serve_proof,
)
from src.routing.derived_measure_proof import AVG_FROM_SUM_COUNT, DIRECT, SUM_OF_SUM, MeasureRollupPlan
from src.routing.derived_serving import (
    build_candidate_manifest,
    build_query_key_requests,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fakes: minimal stand-ins for the ORM objects the pure builders consume.
# ---------------------------------------------------------------------------


class _FakeMeasure:
    def __init__(self, name, physical, stat="sum"):
        self.name = name
        self.default_agg = stat


class _FakeAggColumn:
    def __init__(self, measure_name, stat, physical):
        class _M:
            pass
        self.measure = _M()
        self.measure.name = measure_name
        self.stat_type = stat
        self.physical_col_name = physical


def _normalise_manifest(grain_keys, attribute_edges, passenger_columns):
    """Bring legacy test fixtures onto the canonical-id contract (spec §2.1/§2.4).

    Auto-derives ``key_id=expr:<fp>`` for an expression grain key that carries only
    a fingerprint, and translates a legacy edge's ``key_grain_fingerprint`` +
    ``relationship_id`` into the new ``attribute_key`` + ``key_grain_key_id`` pair
    (and mirrors ``attribute_key`` onto the matching passenger). This keeps each
    test's behavioural intent while exercising the production vocabulary the
    producer now writes. Fixtures that already specify the new fields are untouched.
    """
    gks = []
    fp_to_id: dict[str, str] = {}
    for gk in (grain_keys or []):
        gk = dict(gk)
        fp = gk.get("expression_fingerprint")
        if not gk.get("key_id"):
            if fp:
                gk["key_id"] = f"expr:{fp}"
                gk.setdefault("kind", "ARTIFACT_EXPRESSION")
        if fp and gk.get("key_id"):
            fp_to_id[fp] = gk["key_id"]
        gks.append(gk)
    edges = []
    ak_by_rel: dict[str, str] = {}
    for e in (attribute_edges or []):
        e = dict(e)
        rel = e.get("relationship_id")
        if rel and not e.get("attribute_key"):
            e["attribute_key"] = f"attr:{rel}"
        if e.get("attribute_key") and rel:
            ak_by_rel[str(rel)] = e["attribute_key"]
        if not e.get("key_grain_key_id"):
            legacy_fp = e.get("key_grain_fingerprint")
            if legacy_fp and legacy_fp in fp_to_id:
                e["key_grain_key_id"] = fp_to_id[legacy_fp]
        edges.append(e)
    passengers = []
    for p in (passenger_columns or []):
        p = dict(p)
        rel = p.get("relationship_id")
        if rel and not p.get("attribute_key") and str(rel) in ak_by_rel:
            p["attribute_key"] = ak_by_rel[str(rel)]
        passengers.append(p)
    # Ensure every edge has a mirrored passenger (identity alignment, §2.4) when a
    # detail_passenger_column is present but no passenger row was supplied.
    have_ak = {p.get("attribute_key") for p in passengers}
    for e in edges:
        ak = e.get("attribute_key")
        if ak and ak not in have_ak and e.get("detail_passenger_column"):
            passengers.append({
                "attribute_key": ak,
                "relationship_id": e.get("relationship_id"),
                "passenger_column": e.get("detail_passenger_column"),
            })
            have_ak.add(ak)
    return gks, edges, passengers


class _FakeAgg:
    def __init__(self, *, grain_keys, attribute_edges=None, passenger_columns=None,
                 columns=None, physical_table="agg_x", schema="acme_aggregates",
                 status="fresh", is_stale=False, active_run="run-1",
                 built_for_version_id="ver-1", built_for_epoch=1):
        self.id = uuid.uuid4()
        grain_keys, attribute_edges, passenger_columns = _normalise_manifest(
            grain_keys, attribute_edges, passenger_columns
        )
        self.grain_keys = grain_keys
        self.attribute_edges = attribute_edges or []
        self.passenger_columns = passenger_columns or []
        self.columns = columns or []
        self.physical_table_name = physical_table
        self.target_schema = schema
        self.status = status
        self.is_stale = is_stale
        self.last_refreshed_at = datetime.now(timezone.utc)
        self.active_refresh_run_id = active_run
        # Built for the deployed version of ``_Model`` below.
        self.built_for_version_id = built_for_version_id
        self.built_for_epoch = built_for_epoch
        self.grain = []
        self.grain_physical_cols = []


class _SelExpr:
    def __init__(self, classification, agg_function=None, inner_column=None,
                 alias=None, composable=False):
        self.classification = classification
        self.agg_function = agg_function
        self.inner_column = inner_column
        self.alias = alias
        self.composable = composable


class _LQ:
    def __init__(self, limit=None, offset=None, grain=None, select_expressions=None):
        self.limit = limit
        self.offset = offset
        self.filters = []
        self.order_by = []
        self.having_raw = None
        self.having_columns = []
        self.has_unresolvable_where = False
        self.has_unresolvable_order = False
        self.grain = grain or []
        self.expression_occurrences = []
        self.select_expressions = select_expressions or []
        self.has_complex_sql = False
        self.has_window_functions = False
        self.has_window_aggregate = False
        self.cte_aliases = []


class _BQ:
    def __init__(self, lq, resolved_measures=None):
        self.logical_query = lq
        self.resolved_measures = resolved_measures or []
        self.resolved_filters = []
        self.resolved_measure_filters = []
        self.requested_freshness = None
        self.bound_derived_expressions = []
        self.has_passthrough_expressions = False


async def _aslist(items):
    """Async stand-in for load_active_aggregates."""
    return items


def _bq_with_explicit_sum():
    """A query SELECT SUM(latency) where latency.default_agg is 'p50'."""
    lq = _LQ(select_expressions=[
        _SelExpr("analytical", agg_function="sum", inner_column="latency"),
    ])
    m = _FakeMeasure("latency", "latency__p50", stat="p50")
    return _BQ(lq, resolved_measures=[m])


# ---------------------------------------------------------------------------
# Stage 5 — exact EXPRESSION-KEY identity: project the built physical key.
# ---------------------------------------------------------------------------


def _agg_expr_key():
    return _FakeAgg(
        grain_keys=[{
            "expression_fingerprint": "fp-month",
            "physical_column": "order_month",
            "input_column_ids": ["col-ts"],
        }],
        columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")],
    )


def test_exact_expression_key_direct_read_projects_physical_key():
    agg = _agg_expr_key()
    proof = DerivedServeProof(
        verdict=EXACT, artifact_id=str(agg.id),
        query_key_plans=[DerivedKeyPlan(
            query_key="order_month", plan=DIRECT_EXPRESSION_KEY,
            artifact_key_fingerprint="fp-month",
        )],
        measure_plans=[MeasureRollupPlan(
            measure_name="revenue", requested_stat="sum", plan=SUM_OF_SUM,
        )],
    )
    sql = rewrite_for_derived_exact(
        bound_query=_BQ(_LQ()), aggregate=agg, proof=proof, target_dialect="postgres",
    )
    upper = sql.upper()
    # §8.2 exact direct read: project the physical key + read the stored sum
    # component directly; NO GROUP BY, NO outer SUM() wrap.
    assert "ORDER_MONTH" in upper
    assert "REVENUE__SUM" in upper
    assert "GROUP BY" not in upper
    assert "SUM(" not in upper  # direct component read, not a re-aggregation
    assert 'AS "order_month"'.upper() in upper or "AS ORDER_MONTH" in upper


def test_direct_quantile_at_exact_reads_stored_stat_no_wrap():
    # An exact key identity preserves the tuple, so a DIRECT quantile reads the
    # stored p50 column directly (§7.7) — no outer aggregate around it.
    agg = _FakeAgg(
        grain_keys=[{"expression_fingerprint": "fp-cid", "physical_column": "country_id"}],
        columns=[_FakeAggColumn("latency", "p50", "latency__p50")],
    )
    proof = DerivedServeProof(
        verdict=EXACT, artifact_id=str(agg.id),
        query_key_plans=[DerivedKeyPlan(
            query_key="country_id", plan=DIRECT_EXPRESSION_KEY,
            artifact_key_fingerprint="fp-cid",
        )],
        measure_plans=[MeasureRollupPlan(
            measure_name="latency", requested_stat="p50", plan=DIRECT,
        )],
    )
    sql = rewrite_for_derived_exact(
        bound_query=_BQ(_LQ()), aggregate=agg, proof=proof, target_dialect="postgres",
    )
    upper = sql.upper()
    assert "LATENCY__P50" in upper
    assert "GROUP BY" not in upper


# ---------------------------------------------------------------------------
# Fail-closed: the rewrite refuses everything that is not a pure exact read.
# ---------------------------------------------------------------------------


def test_rewrite_refuses_non_exact_verdict():
    agg = _agg_expr_key()
    proof = DerivedServeProof(verdict=ROLLUP, artifact_id=str(agg.id))
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_derived_exact(
            bound_query=_BQ(_LQ()), aggregate=agg, proof=proof, target_dialect="postgres",
        )


def test_rewrite_refuses_where_having_order_in_v1():
    agg = _agg_expr_key()
    proof = DerivedServeProof(
        verdict=EXACT, artifact_id=str(agg.id),
        query_key_plans=[DerivedKeyPlan(
            query_key="order_month", plan=DIRECT_EXPRESSION_KEY,
            artifact_key_fingerprint="fp-month",
        )],
        measure_plans=[MeasureRollupPlan(
            measure_name="revenue", requested_stat="sum", plan=SUM_OF_SUM,
        )],
    )
    lq_where = _LQ()
    lq_where.filters = [object()]
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_derived_exact(bound_query=_BQ(lq_where), aggregate=agg, proof=proof)
    lq_order = _LQ()
    lq_order.order_by = [("order_month", "asc")]
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_derived_exact(bound_query=_BQ(lq_order), aggregate=agg, proof=proof)
    lq_having = _LQ()
    lq_having.having_raw = "SUM(revenue) > 10"
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_derived_exact(bound_query=_BQ(lq_having), aggregate=agg, proof=proof)
    row_filtered = _BQ(_LQ())
    row_filtered.resolved_filters.append(LogicalFilter("region", "eq", "North", mandatory=True))
    with pytest.raises(AggregateRewriteUnsupported, match="WHERE"):
        rewrite_for_derived_exact(bound_query=row_filtered, aggregate=agg, proof=proof)
    measure_filtered = _BQ(_LQ())
    measure_filtered.resolved_measure_filters.append(
        BoundMeasurePredicate("m-revenue", "revenue", "gt", 10, "sum")
    )
    with pytest.raises(AggregateRewriteUnsupported, match="HAVING"):
        rewrite_for_derived_exact(bound_query=measure_filtered, aggregate=agg, proof=proof)


def test_rewrite_refuses_unresolved_physical_key():
    # A grain-key fingerprint that resolves to no physical column -> fail closed.
    agg = _FakeAgg(grain_keys=[{"expression_fingerprint": "fp-month"}],  # no physical_column
                   columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")])
    proof = DerivedServeProof(
        verdict=EXACT, artifact_id=str(agg.id),
        query_key_plans=[DerivedKeyPlan(
            query_key="order_month", plan=DIRECT_EXPRESSION_KEY,
            artifact_key_fingerprint="fp-month",
        )],
        measure_plans=[MeasureRollupPlan("revenue", "sum", SUM_OF_SUM)],
    )
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_derived_exact(bound_query=_BQ(_LQ()), aggregate=agg, proof=proof)


def test_rewrite_refuses_missing_measure_component():
    # The stored stat column is absent -> _phys_node returns NULL ->
    # fail closed, never emit NULL as if it were the answer.
    agg = _FakeAgg(
        grain_keys=[{"expression_fingerprint": "fp-month", "physical_column": "order_month"}],
        columns=[],  # no revenue__sum column stored
    )
    proof = DerivedServeProof(
        verdict=EXACT, artifact_id=str(agg.id),
        query_key_plans=[DerivedKeyPlan(
            query_key="order_month", plan=DIRECT_EXPRESSION_KEY,
            artifact_key_fingerprint="fp-month",
        )],
        measure_plans=[MeasureRollupPlan("revenue", "sum", SUM_OF_SUM)],
    )
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_derived_exact(bound_query=_BQ(_LQ()), aggregate=agg, proof=proof)


# ---------------------------------------------------------------------------
# Serving adapter: real CandidateManifest lineage from a Phase-3 manifest.
# ---------------------------------------------------------------------------


def test_build_candidate_manifest_carries_real_lineage():
    agg = _FakeAgg(
        grain_keys=[{
            "expression_fingerprint": "fp-month",
            "physical_column": "order_month",
            "input_column_ids": ["col-ts"],
            "date_trunc_unit": "month",
        }],
        # Bug-10627: attribute edges / passengers on a built artifact are ignored.
        attribute_edges=[{
            "relationship_id": "rel-1",
            "key_grain_fingerprint": "fp-cid",
            "detail_passenger_column": "passenger_country_name",
            "cardinality": "BIJECTION",
            "manifest_hash": "mh-1",
        }],
        passenger_columns=[{"passenger_column": "passenger_country_name"}],
    )
    cm = build_candidate_manifest(agg=agg)
    assert "fp-month" in cm.grain_key_fingerprints
    assert cm.grain_key_lineage["fp-month"] == ("col-ts",)
    assert cm.grain_key_units["fp-month"] == "month"
    assert not hasattr(cm, "attribute_edges")
    assert cm.poisoned is False




# ---------------------------------------------------------------------------
# Router flag gate: mode OFF -> byte-identical (None); mode SERVE + EXACT ->
# derived RouteDecision. Tests _try_derived_exact_route directly (no full DB).
# ---------------------------------------------------------------------------


class _BDE:
    """Minimal BoundDerivedExpression stand-in with a GROUP_KEY occurrence."""
    def __init__(self, fingerprint, canonical, occ_id, inputs, phys_inputs=None):
        self.occurrence_ids = [occ_id]
        self.canonical_sql = canonical
        self.expression_fingerprint = fingerprint
        self.semantic_context = {}

        class _Ref:
            def __init__(self, cid, phys):
                self.column_id = cid
                self.physical_column = phys
        phys_inputs = phys_inputs or [None] * len(inputs)
        self.inputs = [_Ref(c, p) for c, p in zip(inputs, phys_inputs)]


class _Occ:
    def __init__(self, occ_id, role, output_alias=None):
        self.occurrence_id = occ_id
        self.role = role
        self.output_alias = output_alias


class _Model:
    def __init__(self):
        self.id = uuid.uuid4()
        self.deployed_version_id = "ver-1"
        self.deploy_epoch = 1


def _derived_bound_query(occ_alias=None, phys_inputs=("order_date",)):
    lq = _LQ()
    lq.expression_occurrences = [_Occ("occ-1", "GROUP_KEY", output_alias=occ_alias)]
    bq = _BQ(lq, resolved_measures=[_FakeMeasure("revenue", "revenue__sum", "sum")])
    bq.bound_derived_expressions = [
        _BDE("fp-month", "DATE_TRUNC('month', order_date)", "occ-1",
             ["col-ts"], phys_inputs=list(phys_inputs)),
    ]
    bq.model = _Model()
    return bq


@pytest.fixture
def derived_serving_system_session(monkeypatch):
    """Serve an explicit ON setting through the real resolver in synthetic route tests."""
    row = Mock()
    row.scalar_one_or_none.return_value = True
    session = SimpleNamespace(execute=AsyncMock(return_value=row))

    async def get_system_db():
        yield session

    monkeypatch.setattr("shared.db.session.get_system_db", get_system_db)
    # Keep the synthetic setting and any prior cached settings out of each other's reads.
    monkeypatch.setattr(resolver, "_cache", resolver._ScopeCache())
    return session


@pytest.mark.asyncio
async def test_router_derived_route_is_noop_when_killswitch_off(
    monkeypatch, derived_serving_system_session,
):
    """Kill-switch OFF -> _try_derived_exact_route returns None IMMEDIATELY (before
    any aggregate load), byte-identical routing (operational-serving item 1)."""
    from src.routing import router as R

    derived_serving_system_session.execute.return_value.scalar_one_or_none.return_value = False
    load = AsyncMock(return_value=[])
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates", load)

    bq = _derived_bound_query()
    out = await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres")
    assert out is None
    derived_serving_system_session.execute.assert_awaited_once()
    load.assert_not_awaited()


@pytest.mark.asyncio
async def test_router_killswitch_counts_as_off_when_it_cannot_be_read(
    monkeypatch, derived_serving_system_session,
):
    """An unreadable kill-switch counts as OFF (Bug-14120): an operator's OFF must
    hold during an incident, so a derived-shaped query that would otherwise be
    eligible does no derived work and falls to ordinary governed routing."""
    from src.routing import router as R

    derived_serving_system_session.execute.side_effect = RuntimeError("system setting unavailable")
    load = AsyncMock(return_value=[])
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates", load)

    out = await R._try_derived_exact_route(
        _derived_bound_query(), db=object(), target_dialect="postgres",
    )
    assert out is None
    derived_serving_system_session.execute.assert_awaited_once()
    load.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_router_derived_route_noop_for_ordinary_query(monkeypatch):
    """A non-derived query (no bound derived expression) is never served here,
    even with the flag on — the shape gate returns None before any aggregate load."""
    from src.routing import router as R

    load = AsyncMock(return_value=[])
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates", load)

    lq = _LQ()
    bq = _BQ(lq, resolved_measures=[_FakeMeasure("revenue", "revenue__sum", "sum")])
    bq.model = _Model()
    bq.bound_derived_expressions = []  # ordinary query
    out = await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres")
    assert out is None
    load.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
@pytest.mark.parametrize("variant_kind", [None, "ytd"])
async def test_router_serves_exact_derived_route_when_killswitch_on(monkeypatch, variant_kind):
    """Serve an exact candidate when enabled. Time comparisons need no inventory."""
    from sqlalchemy.exc import SQLAlchemyError

    from src.routing import router as R

    agg = _FakeAgg(
        grain_keys=[{
            "expression_fingerprint": "fp-month", "physical_column": "order_month",
            "input_column_ids": ["col-ts"],
        }],
        columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")],
        status="fresh",
    )
    agg.grain = ["month_expression"]
    agg.model_id = None
    agg.target_id = None

    async def _load(model_id, db):
        if variant_kind is not None:
            raise SQLAlchemyError("The time-comparison query does not need saved results")
        return [agg]
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates", _load)

    bq = _derived_bound_query()
    bq.resolved_measures[0].variant_kind = variant_kind
    out = await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres")
    if variant_kind is not None:
        assert out is None
        return
    assert out is not None
    assert out.route_type == "aggregate"
    assert out.aggregate_id == str(agg.id)
    assert "ORDER_MONTH" in out.rewritten_query.upper()
    assert "GROUP BY" not in out.rewritten_query.upper()
    # Hit credit is deferred to the caller (only on successful execution).
    assert out.pending_hit_credit is agg
    # F003/Bug-12342: the proved expression identity is persisted for valuation.
    assert out.required_grain == ["month_expression"]
    assert out.grouped_grain == ["month_expression"]
    assert out.requires_exact_grain is True
    assert out.required_statistics == [("revenue", "sum")]


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_derived_route_uses_the_shared_order_among_aggregates_built_for_the_deployed_version(monkeypatch):
    """Among EXACT candidates the derived route serves the one the matcher
    would choose. A previous version or deployment epoch is ineligible even
    with a more recent refresh. Compatible builds sort by refresh time and ID."""
    from src.routing import router as R

    def _month_agg(*, refreshed_days_ago, **stamps):
        agg = _FakeAgg(
            grain_keys=[{
                "expression_fingerprint": "fp-month", "physical_column": "order_month",
                "input_column_ids": ["col-ts"],
            }],
            columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")],
            **stamps,
        )
        agg.last_refreshed_at -= timedelta(days=refreshed_days_ago)
        agg.model_id = None
        agg.target_id = None
        return agg

    other_version = _month_agg(refreshed_days_ago=0, built_for_version_id="ver-0")
    other_epoch = _month_agg(refreshed_days_ago=0, built_for_epoch=0)
    older = _month_agg(refreshed_days_ago=2)
    newer = _month_agg(refreshed_days_ago=1)
    tied = _month_agg(refreshed_days_ago=1)
    tied.last_refreshed_at = newer.last_refreshed_at
    preferred, secondary = sorted([newer, tied], key=lambda agg: str(agg.id))

    async def _load(model_id, db):
        return [other_version, older, other_epoch, secondary, preferred]
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates", _load)

    out = await R._try_derived_exact_route(
        _derived_bound_query(), db=object(), target_dialect="postgres",
    )
    assert out is not None
    assert out.aggregate_id == str(preferred.id)


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_the_derived_route_skips_an_aggregate_whose_storing_database_behaves_differently(monkeypatch):
    """G22-R1-01 (constitution 4.17): the derived EXACT route runs the same
    measured-behaviour check as every other aggregate route."""
    from src.routing import router as R

    agg = _FakeAgg(
        grain_keys=[{
            "expression_fingerprint": "fp-month", "physical_column": "order_month",
            "input_column_ids": ["col-ts"],
        }],
        columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")],
        status="fresh",
    )
    agg.model_id = None
    agg.target_id = None

    async def _load(model_id, db):
        return [agg]

    async def _differs(bound_query, artifact, db, **kw):
        return "is answered differently by its storing database than by the source"
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates", _load)
    monkeypatch.setattr("src.routing.cross_connection_parity.parity_refusal", _differs)

    out = await R._try_derived_exact_route(_derived_bound_query(), db=object(), target_dialect="postgres")

    assert out is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_router_derived_route_none_when_candidate_unhealthy_falls_through(monkeypatch):
    """Operational-serving item 4 (router seam): when no candidate yields an
    EXACT proof, ``try_build_exact_proof`` returns None for every candidate. ``_try_derived_exact_
    route`` must then return None WITHOUT raising, so the router falls through to
    ordinary aggregate / source routing (never a forced raw source, never a wrong
    number). Kill-switch is ON — proving health, not the switch, is the gate."""
    from src.routing import router as R

    agg = _FakeAgg(
        grain_keys=[{
            "expression_fingerprint": "fp-month", "physical_column": "order_month",
            "input_column_ids": ["col-ts"],
        }],
        columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")],
        status="fresh",
    )
    agg.model_id = None
    agg.target_id = None

    async def _load(model_id, db):
        return [agg]
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates", _load)

    # Simulate an unservable candidate: no EXACT proof is produced for any candidate.
    async def _no_proof(**kw):
        return None
    monkeypatch.setattr(
        "src.routing.derived_serving.try_build_exact_proof", _no_proof,
    )

    bq = _derived_bound_query()
    out = await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres")
    # Relabel refused -> None -> caller continues to ordinary routing (not raw source).
    assert out is None


# ---------------------------------------------------------------------------
# §9.1 CLS for the EXPRESSION-KEY path: grouping by a function of a restricted
# input column must deny the derived route (the alias must not hide the input).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
@pytest.mark.parametrize(
    "case, expected_route, expected_refusal",
    [
        ("overdue", "aggregate", None),
        ("max_age_exceeded", None, LegalityReason.MAX_AGE_EXCEEDED),
        ("as_of_unproven", None, LegalityReason.AS_OF_UNPROVEN),
        ("as_of_proven", "aggregate", None),
        ("invalidated", None, LegalityReason.STALE),
    ],
)
async def test_derived_route_respects_aggregate_freshness(
    monkeypatch, case, expected_route, expected_refusal,
):
    """Bug-17832: Check the route and freshness verdict for an eligible candidate."""
    from src.routing import derived_serving, router as R

    agg = _month_agg()
    agg.model_id = None
    agg.target_id = None
    agg.last_refreshed_at -= timedelta(days=7)
    bq = _derived_bound_query()

    if case == "overdue":
        agg.refresh_policy = SimpleNamespace(is_enabled=True, cron_expression="0 * * * *")
    if case == "max_age_exceeded":
        bq.requested_freshness = RequestedFreshness(FreshnessMode.MAX_AGE, max_age_seconds=3600)
    if case.startswith("as_of"):
        snapshot_at = agg.last_refreshed_at
        if case == "as_of_proven":
            snapshot_at -= timedelta(hours=1)
            agg.proven_as_of_watermark = snapshot_at.isoformat()
        bq.requested_freshness = RequestedFreshness(FreshnessMode.AS_OF, as_of=snapshot_at)
    if case == "invalidated":
        agg.invalid_reason = "Source changed"

    load = AsyncMock(return_value=[agg])
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates", load)

    verdicts = []
    evaluate_freshness = derived_serving.evaluate_requested_freshness

    def record_freshness(**kwargs):
        verdict = evaluate_freshness(**kwargs)
        verdicts.append(verdict)
        return verdict

    monkeypatch.setattr(derived_serving, "evaluate_requested_freshness", record_freshness)

    tenant_session = object()
    decision = await R._try_derived_exact_route(bq, db=tenant_session, target_dialect="postgres")
    load.assert_awaited_once_with(bq.model.id, tenant_session)
    assert [(verdict.ok, verdict.reason) for verdict in verdicts] == [
        (expected_route is not None, expected_refusal),
    ]
    assert (decision.route_type if decision else None) == expected_route


# ---------------------------------------------------------------------------
# §8.2: the served column uses the query's REQUESTED output alias, not the
# canonical SQL text — byte-for-byte column-name parity with the source path.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_served_column_uses_requested_output_alias(monkeypatch):
    from src.routing import router as R

    agg = _FakeAgg(
        grain_keys=[{"expression_fingerprint": "fp-month", "physical_column": "order_month",
                     "input_column_ids": ["col-ts"]}],
        columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")],
    )
    agg.model_id = None
    agg.target_id = None

    async def _load(model_id, db):
        return [agg]
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates", _load)

    # The query aliased the derived key as "sales_month".
    bq = _derived_bound_query(occ_alias="sales_month")
    out = await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres")
    assert out is not None
    # The projection alias is the requested output alias, not the canonical SQL.
    assert "SALES_MONTH" in out.rewritten_query.upper()
    assert "DATE_TRUNC" not in out.rewritten_query.upper()


# ---------------------------------------------------------------------------
# Fable R1 findings — tuple completeness, identity, stat, complex-SQL gates.
# ---------------------------------------------------------------------------


def _month_agg():
    return _FakeAgg(
        grain_keys=[{"expression_fingerprint": "fp-month", "physical_column": "order_month",
                     "input_column_ids": ["col-ts"]}],
        columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")],
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_mixed_tuple_expr_plus_bare_dim_is_not_exact(monkeypatch):
    """F1: GROUP BY DATE_TRUNC('month', ts), region against a month-only artifact
    must NOT serve — the bare 'region' key is uncovered -> SOURCE_ONLY."""
    from src.routing import router as R

    agg = _month_agg()
    agg.model_id = None
    agg.target_id = None
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates",
                        lambda model_id, db: _aslist([agg]))

    bq = _derived_bound_query()
    bq.logical_query.grain = ["region"]  # extra bare group dimension
    out = await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres")
    assert out is None  # mixed tuple -> not exact -> source


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_extra_physical_artifact_key_blocks_exact(monkeypatch):
    """F2: a (month, region)-grain artifact where region has NO fingerprint must
    NOT be served as EXACT for a GROUP BY month query — region is an uncovered
    artifact key, so the set cover fails -> source."""
    from src.routing import router as R

    agg = _FakeAgg(
        grain_keys=[
            {"expression_fingerprint": "fp-month", "physical_column": "order_month",
             "input_column_ids": ["col-ts"]},
            {"key_id": "dim:region", "physical_column": "region"},  # NO fingerprint
        ],
        columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")],
    )
    agg.model_id = None
    agg.target_id = None
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates",
                        lambda model_id, db: _aslist([agg]))

    bq = _derived_bound_query()  # GROUP BY month only
    out = await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres")
    assert out is None  # extra artifact key uncovered -> not exact -> source


@pytest.mark.asyncio
async def test_explicit_aggregate_function_overrides_default_agg(monkeypatch):
    """F3: SUM(latency) where latency.default_agg='p50' must request 'sum', not the
    stored median — the explicit query function wins."""
    from src.routing import router as R
    from src.routing.derived_expression_proof import MeasureRequest

    reqs = R._build_measure_requests(_bq_with_explicit_sum())
    assert reqs is not None
    latency = [r for r in reqs if r.measure_name == "latency"]
    assert latency and latency[0].requested_stat == "sum"


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_complex_sql_query_is_not_served(monkeypatch):
    """F4: a CTE / complex-SQL derived query must never take the derived route
    (inner predicates would be silently dropped)."""
    from src.routing import router as R

    load = AsyncMock(return_value=[])
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates", load)

    bq = _derived_bound_query()
    bq.logical_query.has_complex_sql = True
    out = await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres")
    assert out is None
    load.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_expression_leaf_lineage_mismatch_is_not_exact(monkeypatch):
    """F6: an exact fingerprint match with a DIFFERENT bound leaf column (same
    canonical name, different relation) must NOT serve -> source (§7.3 cond. 2)."""
    from src.routing import router as R

    # Artifact key's stored leaf is col-A; the query expression's leaf is col-B.
    agg = _FakeAgg(
        grain_keys=[{"expression_fingerprint": "fp-month", "physical_column": "order_month",
                     "input_column_ids": ["col-A"]}],
        columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")],
    )
    agg.model_id = None
    agg.target_id = None
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates",
                        lambda model_id, db: _aslist([agg]))

    bq = _derived_bound_query()  # BDE leaf column_id is 'col-ts' (!= col-A)
    out = await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres")
    assert out is None  # lineage mismatch -> fail closed


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_empty_expression_leaf_lineage_is_not_exact(monkeypatch):
    """F6: when the binder left the query expression's leaf column IDs empty
    (Phase-1 default), an exact serve must fail closed -> source."""
    from src.routing import router as R

    agg = _month_agg()
    agg.model_id = None
    agg.target_id = None
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates",
                        lambda model_id, db: _aslist([agg]))

    bq = _derived_bound_query()
    # Simulate the Phase-1 binder: leaf column_id is empty.
    bq.bound_derived_expressions[0].inputs[0].column_id = ""
    out = await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres")
    assert out is None  # no stable leaf id -> cannot prove §7.3 cond. 2 -> source

    # A newly bound model relation must not borrow a matching physical
    # column from a different dimension with the same published name.
    bq.logical_query.admitted_model_relations = (("orders",),)
    bq.bound_derived_expressions[0].inputs[0].dimension_id = "other-date"
    bq.resolved_dimensions_by_name = {
        "order_date": SimpleNamespace(id="date", source_column_id="col-ts"),
    }
    assert await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres") is None



# ---------------------------------------------------------------------------
# R2 reachability (real parser, not mocks): the feature's own target shape
# — GROUP BY DATE_TRUNC(...) — must NOT be rejected by the shape/measure gates.
# ---------------------------------------------------------------------------


def test_measure_requests_do_not_bail_on_the_derived_group_key_real_parser():
    """R2 F1/F2: a real ``SELECT DATE_TRUNC('month', ts), SUM(revenue) GROUP BY
    DATE_TRUNC('month', ts)`` parses to a PASSTHROUGH group-key SELECT item; the
    measure builder must SKIP that key item (not bail) and return the SUM measure.
    Driven through the REAL parser so the binder/parser producer contract is
    covered — the mocks hid this in R1."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.routing import router as R

    lq = parse_sql_to_ir(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(revenue) AS rev "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)",
        "m1",
    )
    assert lq.has_function_grain is True  # the feature's target shape
    bq = _BQ(lq, resolved_measures=[_FakeMeasure("revenue", "revenue__sum", "sum")])
    reqs = R._build_measure_requests(bq)
    assert reqs is not None  # must NOT bail on the projected derived key
    assert [(r.measure_name, r.requested_stat) for r in reqs] == [("revenue", "sum")]


def test_measure_requests_explicit_stat_over_default_agg_real_parser():
    """R2/F3 through the real parser: SUM(latency) over a p50-default measure
    requests 'sum', never the stored median."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.routing import router as R

    lq = parse_sql_to_ir(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(latency) AS l "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)",
        "m1",
    )
    bq = _BQ(lq, resolved_measures=[_FakeMeasure("latency", "latency__p50", "p50")])
    reqs = R._build_measure_requests(bq)
    assert reqs is not None
    assert reqs[0].requested_stat == "sum"  # explicit function wins


def test_measure_requests_explicit_stat_case_insensitive_join_real_parser():
    """Fable R2 F4: SUM(revenue) where the model's canonical measure name is
    'Revenue' (default_agg p50) must request 'sum', not the stored median — the
    query-spelling vs canonical-name join is case-insensitive (binder parity)."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.routing import router as R

    lq = parse_sql_to_ir(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(revenue) AS total "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)",
        "m1",
    )
    # Model measure canonically named 'Revenue' (different case) with p50 default.
    bq = _BQ(lq, resolved_measures=[_FakeMeasure("Revenue", "Revenue__p50", "p50")])
    reqs = R._build_measure_requests(bq)
    assert reqs is not None
    assert reqs[0].requested_stat == "sum"  # NOT p50 (median) under an explicit SUM


def test_compound_aggregate_passthrough_still_bails_real_parser():
    """A compound-aggregate passthrough (SUM(a)/SUM(b)) must still bail to source —
    the exact read cannot serve a composed statistic."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.routing import router as R

    lq = parse_sql_to_ir(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(a) / SUM(b) AS ratio "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)",
        "m1",
    )
    bq = _BQ(lq, resolved_measures=[_FakeMeasure("a", "a__sum", "sum")])
    reqs = R._build_measure_requests(bq)
    assert reqs is None  # composed/aggregate passthrough -> source


def _real_bq_and_fp(sql):
    """Build a BoundQuery over the REAL parser with a fingerprint-aligned BDE."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from shared.semantic.derived_expression import canonicalise_sql

    lq = parse_sql_to_ir(sql, "m1")
    fp = canonicalise_sql("DATE_TRUNC('MONTH', order_date)",
                          input_dialect=lq.input_dialect).fingerprint

    class _Ref:
        column_id = "col-ts"
        physical_column = "order_date"

    class _RBDE:
        expression_fingerprint = fp
        canonical_sql = "DATE_TRUNC('MONTH', order_date)"
        occurrence_ids = []
        inputs = [_Ref()]
        semantic_context = {}

    bq = _BQ(lq, resolved_measures=[_FakeMeasure("revenue", "revenue__sum", "sum")])
    bq.bound_derived_expressions = [_RBDE()]
    return bq, fp


def _exact_proof(agg_id, fp):
    from src.routing.derived_measure_proof import SUM_OF_SUM as _S
    return DerivedServeProof(
        verdict=EXACT, artifact_id=str(agg_id),
        query_key_plans=[DerivedKeyPlan(query_key="m", plan=DIRECT_EXPRESSION_KEY,
                                        artifact_key_fingerprint=fp)],
        measure_plans=[MeasureRollupPlan("revenue", "sum", _S)],
    )


def test_select_shape_guard_good_shape_serves_real_parser():
    """The clean target shape (one derived key + one bare SUM) serves."""
    bq, fp = _real_bq_and_fp(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(revenue) AS rev "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)")
    agg = _FakeAgg(grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
                   columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")])
    sql = rewrite_for_derived_exact(bound_query=bq, aggregate=agg,
                                    proof=_exact_proof(agg.id, fp), target_dialect="postgres")
    assert "ORDER_MONTH" in sql.upper()
    assert "REVENUE__SUM" in sql.upper()
    assert "GROUP BY" not in sql.upper()


@pytest.mark.parametrize("function, plan", [("SUM", SUM_OF_SUM), ("AVG", AVG_FROM_SUM_COUNT)])
@pytest.mark.parametrize("argument", ["DISTINCT revenue", "DISTINCT o.revenue", "o.revenue"])
def test_exact_ordinary_statistics_require_ordinary_inputs(function, plan, argument):
    """Bug-19048. A qualifier cannot turn distinct inputs into ordinary inputs."""
    bq, fp = _real_bq_and_fp(
        f"SELECT {function}({argument}) AS total FROM orders AS o GROUP BY DATE_TRUNC('month', order_date)"
    )
    agg = _FakeAgg(grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
                   columns=[_FakeAggColumn("revenue", stat, f"revenue__{stat}") for stat in ("sum", "count")])
    proof = _exact_proof(agg.id, fp)
    proof.measure_plans = [MeasureRollupPlan("revenue", function.lower(), plan)]
    kwargs = dict(bound_query=bq, aggregate=agg, proof=proof, target_dialect="postgres")
    if argument.startswith("DISTINCT"):
        with pytest.raises(AggregateRewriteUnsupported, match="not a bare aggregate"):
            rewrite_for_derived_exact(**kwargs)
    else:
        tree = sqlglot.parse_one(rewrite_for_derived_exact(**kwargs), read="postgres")
        assert tree.named_selects == ["total"]


@pytest.mark.parametrize("distinct", [False, True])
def test_exact_projection_without_group_key_preserves_distinct(distinct):
    """Bug-19049. Deduplicate the requested projection even when it omits the key."""
    bq, fp = _real_bq_and_fp(
        f"SELECT {'DISTINCT ' if distinct else ''}SUM(revenue) AS total "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)"
    )
    agg = _FakeAgg(grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
                   columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")])
    sql = rewrite_for_derived_exact(bound_query=bq, aggregate=agg,
                                    proof=_exact_proof(agg.id, fp), target_dialect="postgres")
    tree = sqlglot.parse_one(sql, read="postgres")
    assert tree.named_selects == ["total"]
    assert bool(tree.args.get("distinct")) is distinct


def test_derived_exact_bigquery_select_item_matches_postgres_values():
    """Bug-13319: a quoted BigQuery key reads the same exact aggregate rows as PostgreSQL."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from shared.semantic.derived_expression import canonicalise_sql

    fp = canonicalise_sql('LOWER("region")', input_dialect="postgres").fingerprint
    agg = _FakeAgg(
        grain_keys=[{"expression_fingerprint": fp, "physical_column": "region_lower"}],
        columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")],
    )
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("ATTACH DATABASE ':memory:' AS acme_aggregates")
        conn.execute("CREATE TABLE orders (region TEXT, revenue INTEGER)")
        conn.executemany("INSERT INTO orders VALUES (?, ?)",
                         [("NORTH", 5), ("North", 7), ("SOUTH", 3)])
        conn.execute('CREATE TABLE acme_aggregates.agg_x (region_lower TEXT, revenue__sum INTEGER)')
        conn.executemany("INSERT INTO acme_aggregates.agg_x VALUES (?, ?)",
                         [("north", 12), ("south", 3)])

        for dialect, quoted in (("postgres", '"'), ("bigquery", "`")):
            query = (f"SELECT LOWER({quoted}region{quoted}) AS r, "
                     "SUM(revenue) AS total FROM orders "
                     f"GROUP BY LOWER({quoted}region{quoted})")
            lq = parse_sql_to_ir(query, "m1", input_dialect=dialect)
            bq = _BQ(lq, resolved_measures=[_FakeMeasure("revenue", "revenue__sum")])
            bq.bound_derived_expressions = [
                _BDE(fp, 'LOWER("region")', "occ-1", ["col-region"], phys_inputs=["region"]),
            ]
            served_sql = rewrite_for_derived_exact(
                bound_query=bq, aggregate=agg, proof=_exact_proof(agg.id, fp),
                target_dialect=dialect,
            )
            expected = sorted(conn.execute(query).fetchall())
            assert expected == [("north", 12), ("south", 3)]
            assert sorted(conn.execute(served_sql).fetchall()) == expected
    finally:
        conn.close()


def test_select_shape_guard_drops_nothing_extra_projection_bails():
    """F2a: an extra projection (scalar of the grouped key) must route to source
    rather than be silently dropped."""
    bq, fp = _real_bq_and_fp(
        "SELECT DATE_TRUNC('month', order_date) AS m, "
        "CAST(DATE_TRUNC('month', order_date) AS DATE) AS d, SUM(revenue) AS rev "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)")
    agg = _FakeAgg(grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
                   columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")])
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_derived_exact(bound_query=bq, aggregate=agg,
                                  proof=_exact_proof(agg.id, fp), target_dialect="postgres")


def test_select_shape_guard_wrapped_measure_bails():
    """F2c: a wrapped measure ROUND(SUM(x),2) must route to source (wrapper would be
    dropped and the raw component served)."""
    bq, fp = _real_bq_and_fp(
        "SELECT DATE_TRUNC('month', order_date) AS m, ROUND(SUM(revenue), 2) AS r "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)")
    agg = _FakeAgg(grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
                   columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")])
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_derived_exact(bound_query=bq, aggregate=agg,
                                  proof=_exact_proof(agg.id, fp), target_dialect="postgres")


def test_select_shape_guard_hidden_aggregate_bails():
    """F3: a passthrough hiding an aggregate the proof did not map must route to
    source (the aggregate would be silently dropped)."""
    bq, fp = _real_bq_and_fp(
        "SELECT DATE_TRUNC('month', order_date) AS m, ROUND(SUM(price*qty), 2) AS r, "
        "SUM(revenue) AS total FROM orders GROUP BY DATE_TRUNC('month', order_date)")
    agg = _FakeAgg(grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
                   columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")])
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_derived_exact(bound_query=bq, aggregate=agg,
                                  proof=_exact_proof(agg.id, fp), target_dialect="postgres")


def test_duplicate_select_items_preserve_arity_and_labels():
    """Spec §3.4: duplicate projections of the same grouped key are emitted ONE per
    SELECT ordinal under their OWN aliases (source arity/labels preserved), not
    merged to one column. The walk reuses the same proven key plan per ordinal, so
    ``a`` and ``b`` both appear and the arity guard passes (bound output count ==
    SELECT-item count)."""
    bq, fp = _real_bq_and_fp(
        "SELECT DATE_TRUNC('month', order_date) AS a, "
        "DATE_TRUNC('month', order_date) AS b, SUM(revenue) AS rev "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)")
    agg = _FakeAgg(grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
                   columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")])
    sql = rewrite_for_derived_exact(bound_query=bq, aggregate=agg,
                                    proof=_exact_proof(agg.id, fp), target_dialect="postgres")
    up = sql.upper()
    # Both duplicate key projections appear under their own aliases + the measure.
    assert '"A"' in up and '"B"' in up and '"REV"' in up
    assert up.count("ORDER_MONTH") == 2  # one per duplicate key ordinal


def test_measure_served_under_requested_alias_not_measure_name():
    """Fable R3 F2: an aliased measure serves under the query's alias (total_rev),
    not the measure name — column-name parity with source."""
    bq, fp = _real_bq_and_fp(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(revenue) AS total_rev "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)")
    agg = _FakeAgg(grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
                   columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")])
    sql = rewrite_for_derived_exact(bound_query=bq, aggregate=agg,
                                    proof=_exact_proof(agg.id, fp), target_dialect="postgres")
    assert "TOTAL_REV" in sql.upper()  # requested alias preserved


def test_unaliased_measure_forces_source_label_parity():
    """Fable R3 F2: a measure with no explicit alias has no faithful source label to
    reproduce -> route to source."""
    bq, fp = _real_bq_and_fp(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(revenue) "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)")
    agg = _FakeAgg(grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
                   columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")])
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_derived_exact(bound_query=bq, aggregate=agg,
                                  proof=_exact_proof(agg.id, fp), target_dialect="postgres")


@pytest.mark.asyncio
@pytest.mark.usefixtures("derived_serving_system_session")
async def test_select_star_derived_query_routes_to_source(monkeypatch):
    """Fable R3 F4: a SELECT * derived-grain query must route to source (it expands
    to every measure at default_agg and the shape guard cannot vet an empty SELECT
    list — serving it would fabricate an answer for possibly-invalid SQL)."""
    from src.routing import router as R

    load = AsyncMock(return_value=[])
    monkeypatch.setattr("src.semantic.binder.load_active_aggregates", load)

    bq = _derived_bound_query()
    bq.logical_query.select_star = True
    out = await R._try_derived_exact_route(bq, db=object(), target_dialect="postgres")
    assert out is None
    load.assert_not_awaited()


def test_uncovered_group_key_occurrence_forces_source():
    """§7.8: a GROUP_KEY expression occurrence with NO bound derived expression
    (binder failed to bind it) must make the tuple uncoverable -> SOURCE_ONLY, so a
    second unbound grouping is never silently dropped."""
    from src.routing.derived_serving import build_query_key_requests

    lq = _LQ()
    # Two GROUP_KEY occurrences, but only ONE is bound (occ-1).
    lq.expression_occurrences = [
        _Occ("occ-1", "GROUP_KEY", output_alias="m"),
        _Occ("occ-2", "GROUP_KEY", output_alias="flag"),  # unbound
    ]
    bq = _BQ(lq)
    bq.bound_derived_expressions = [
        _BDE("fp-month", "DATE_TRUNC('month', order_date)", "occ-1",
             ["col-ts"], phys_inputs=["order_date"]),
    ]
    keys = build_query_key_requests(bq)
    # One real expression key + one unservable placeholder for the unbound occurrence.
    kinds = [(k.kind, k.fingerprint) for k in keys]
    assert ("EXPRESSION", "fp-month") in kinds
    assert any(k.kind == "EXPRESSION" and k.fingerprint is None for k in keys)
    # And the proof over any candidate rejects (a None-fingerprint key can't cover).
    cm = CandidateManifest(
        artifact_id="a", is_active=True, is_stale=False, active_refresh_run_id="run-1",
        grain_key_fingerprints=frozenset({"fp-month"}),
    )
    proof = build_serve_proof(
        query_keys=keys, measures=[MeasureRequest("revenue", "sum")], candidate=cm,
    )
    assert proof.verdict == SOURCE_ONLY


# ---------------------------------------------------------------------------
# F1: binder stable-UUID leaf binding (§7.1) — reachability + fail-closed.
# These drive the REAL parser -> real binder helper so the producer contract
# (not a mock) is covered; the R1/R2 mocks hardcoded column_id, hiding this.
# ---------------------------------------------------------------------------


def test_binder_populates_stable_leaf_column_id_real_parser():
    """§7.1: the binder resolves a derived-expression leaf's physical column NAME to
    its stable ModelColumn id and sets BoundColumnRef.column_id. Driven through the
    REAL parser occurrences so the producer contract is covered. This is the F1
    reachability fix: with a non-empty leaf id, the §7.3 cond. 2 lineage gate
    (_exact_lineage_matches) now PASSES for a real derived query (previously it
    fail-closed for every query because column_id was always "")."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import _build_bound_derived_expressions
    from src.routing.derived_serving import (
        _exact_lineage_matches,
        build_query_key_requests,
    )
    from src.routing.derived_expression_proof import CandidateManifest

    lq = parse_sql_to_ir(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(revenue) AS rev "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)",
        "m1",
    )
    # Real deployed-snapshot name->id map (the leaf physical column resolves here).
    id_map = {"order_date": "col-order-date-uuid", "revenue": "col-revenue-uuid"}
    bdes = _build_bound_derived_expressions(
        lq.expression_occurrences,
        model_id="m1",
        physical_columns={"order_date", "revenue"},
        physical_column_ids=id_map,
    )
    assert bdes, "the DATE_TRUNC group key must bind to a derived expression"
    leaf_ids = [ref.column_id for bde in bdes for ref in bde.inputs]
    # The order_date leaf now carries its STABLE id (not "").
    assert "col-order-date-uuid" in leaf_ids
    assert all(cid for cid in leaf_ids), "no leaf may keep an empty column_id here"

    # And the §7.3 cond. 2 lineage gate now PASSES against a manifest whose stored
    # grain key carries the SAME leaf id (previously impossible with column_id="").
    class _BQReal:
        logical_query = lq
        bound_derived_expressions = bdes

    keys = build_query_key_requests(_BQReal())
    fp = bdes[0].expression_fingerprint
    _kid = f"expr:{fp}"
    candidate = CandidateManifest(
        artifact_id="a", is_active=True, is_stale=False, active_refresh_run_id="run-1",
        grain_key_fingerprints=frozenset({fp}),
        grain_key_lineage={fp: ("col-order-date-uuid",)},
        grain_key_ids=frozenset({_kid}),
        grain_key_id_by_fingerprint={fp: _kid},
        grain_key_lineage_by_id={_kid: ("col-order-date-uuid",)},
    )
    assert _exact_lineage_matches(keys, candidate) is True


def test_binder_empty_id_map_keeps_leaf_unresolved_and_gate_fails_closed():
    """Guard integrity: with NO id map (or an unresolved leaf name), the leaf keeps
    column_id="" and the lineage gate FAILS CLOSED — proving the F1 fix does not
    weaken _exact_lineage_matches (the fingerprint-collision guard). An unresolved
    leaf is safe (source), never a wrong serve."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import _build_bound_derived_expressions
    from src.routing.derived_serving import (
        _exact_lineage_matches,
        build_query_key_requests,
    )
    from src.routing.derived_expression_proof import CandidateManifest

    lq = parse_sql_to_ir(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(revenue) AS rev "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)",
        "m1",
    )
    bdes = _build_bound_derived_expressions(
        lq.expression_occurrences,
        model_id="m1",
        physical_columns={"order_date", "revenue"},
        physical_column_ids={},  # unavailable -> every leaf keeps column_id=""
    )
    assert bdes
    assert all(ref.column_id == "" for bde in bdes for ref in bde.inputs)

    class _BQReal:
        logical_query = lq
        bound_derived_expressions = bdes

    keys = build_query_key_requests(_BQReal())
    fp = bdes[0].expression_fingerprint
    candidate = CandidateManifest(
        artifact_id="a", is_active=True, is_stale=False, active_refresh_run_id="run-1",
        grain_key_fingerprints=frozenset({fp}),
        grain_key_lineage={fp: ("col-order-date-uuid",)},
    )
    # Empty query-side lineage -> fail closed even though the fingerprint matches.
    assert _exact_lineage_matches(keys, candidate) is False


def test_binder_lineage_id_mismatch_fails_closed_collision_guard():
    """§7.3 cond. 2: even with a NON-empty leaf id, a MISMATCH between the query
    leaf id and the manifest grain-key lineage fails closed — the collision guard
    (two same-named columns in different relations) still bites."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import _build_bound_derived_expressions
    from src.routing.derived_serving import (
        _exact_lineage_matches,
        build_query_key_requests,
    )
    from src.routing.derived_expression_proof import CandidateManifest

    lq = parse_sql_to_ir(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(revenue) AS rev "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)",
        "m1",
    )
    bdes = _build_bound_derived_expressions(
        lq.expression_occurrences,
        model_id="m1",
        physical_columns={"order_date"},
        physical_column_ids={"order_date": "orders.created_at.id"},
    )

    class _BQReal:
        logical_query = lq
        bound_derived_expressions = bdes

    keys = build_query_key_requests(_BQReal())
    fp = bdes[0].expression_fingerprint
    # Manifest key was built over a DIFFERENT physical column (same name, other table).
    candidate = CandidateManifest(
        artifact_id="a", is_active=True, is_stale=False, active_refresh_run_id="run-1",
        grain_key_fingerprints=frozenset({fp}),
        grain_key_lineage={fp: ("returns.created_at.id",)},
    )
    assert _exact_lineage_matches(keys, candidate) is False


def test_snapshot_id_map_poisons_ambiguous_cross_table_name():
    """R1 F1 (both reviewers, HIGH): a physical column NAME that exists in >1 table
    (ModelColumn is unique only per (table, name)) must NOT resolve to an arbitrary
    'winner' id — an unqualified leaf cannot be disambiguated, so a query over table
    A could bind table B's id and fake a §7.3 cond. 2 match (wrong-number serve). The
    id map POISONS the ambiguous name (omits it) so the leaf binds column_id="" and
    fails closed to source, deterministically regardless of snapshot iteration
    order. A UNIQUE name still resolves."""
    from src.semantic.snapshot_resolver import _build_shape
    import uuid as _uuid

    model_id = _uuid.uuid4()
    snapshot = {
        "measures": [], "dimensions": [], "hierarchies": [],
        "columns": [
            # Same lowercased name in two different tables -> ambiguous -> poisoned.
            {"id": str(label_id("id-orders-created")), "column_name": "created_at",
             "model_table_id": str(label_id("t-orders")), "is_hidden": False},
            {"id": str(label_id("id-returns-created")), "column_name": "created_at",
             "model_table_id": str(label_id("t-returns")), "is_hidden": False},
            # Unique name -> resolves normally.
            {"id": str(label_id("id-orders-revenue")), "column_name": "revenue",
             "model_table_id": str(label_id("t-orders")), "is_hidden": False},
        ],
    }
    shape = _build_shape(model_id, snapshot)
    # Ambiguous name is NOT in the id map (no arbitrary winner).
    assert "created_at" not in shape.physical_column_ids
    # Unique names require FROM scope too; qualification retains the real id.
    assert "revenue" not in shape.physical_column_ids
    assert shape.qualified_column_ids[(str(label_id("t-orders")), "revenue")] == str(label_id("id-orders-revenue"))
    assert shape.qualified_column_ids[(str(label_id("t-orders")), "created_at")] == str(label_id("id-orders-created"))
    assert shape.qualified_column_ids[(str(label_id("t-returns")), "created_at")] == str(label_id("id-returns-created"))
    # Both names still appear in the physical-name sets (name-level behaviour
    # unchanged; only the id map is collision-safe).
    assert {"created_at", "revenue"} <= shape.physical_columns_all


def test_ambiguous_leaf_binds_empty_id_and_fails_closed_end_to_end():
    """End-to-end of R1 F1: a derived expression over an AMBIGUOUS bare leaf name
    binds column_id="" (map poisoned it) and the lineage gate fails closed even
    against a manifest that stored one of the colliding ids — no wrong serve."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import _build_bound_derived_expressions
    from src.semantic.snapshot_resolver import _build_shape
    from src.routing.derived_serving import (
        _exact_lineage_matches,
        build_query_key_requests,
    )
    from src.routing.derived_expression_proof import CandidateManifest
    import uuid as _uuid

    snapshot = {
        "measures": [], "dimensions": [], "hierarchies": [],
        "columns": [
            {"id": str(label_id("id-A-created")), "column_name": "created_at",
             "model_table_id": str(label_id("t-A")), "is_hidden": False},
            {"id": str(label_id("id-B-created")), "column_name": "created_at",
             "model_table_id": str(label_id("t-B")), "is_hidden": False},
        ],
    }
    id_map = _build_shape(_uuid.uuid4(), snapshot).physical_column_ids

    lq = parse_sql_to_ir(
        "SELECT DATE_TRUNC('month', created_at) AS m, SUM(revenue) AS r "
        "FROM orders GROUP BY DATE_TRUNC('month', created_at)",
        "m1",
    )
    bdes = _build_bound_derived_expressions(
        lq.expression_occurrences, model_id="m1",
        physical_columns={"created_at", "revenue"}, physical_column_ids=id_map,
    )
    # The ambiguous leaf got no id.
    assert all(ref.column_id == "" for bde in bdes for ref in bde.inputs)

    class _BQReal:
        logical_query = lq
        bound_derived_expressions = bdes

    keys = build_query_key_requests(_BQReal())
    fp = bdes[0].expression_fingerprint
    # A manifest that stored one of the colliding ids must NOT be matched.
    candidate = CandidateManifest(
        artifact_id="a", is_active=True, is_stale=False, active_refresh_run_id="run-1",
        grain_key_fingerprints=frozenset({fp}),
        grain_key_lineage={fp: (str(label_id("id-B-created")),)},
    )
    assert _exact_lineage_matches(keys, candidate) is False


def test_source_only_expression_binds_no_leaf_ids():
    """R2 F1: an expression the binder marks source-only (unknown function) must NOT
    carry serving leaf ids even when the leaf names resolve — an unknown/volatile
    function must never serve by exact identity ('unknown function -> source-only')."""
    from src.semantic.binder import _build_bound_derived_expressions
    from src.ir.logical_query import ExpressionOccurrence

    # A GROUP BY over an UNKNOWN function of a known column. NONEXISTENT_FN is not in
    # the semantic registry -> has_unknown_function -> rejection set.
    occ = ExpressionOccurrence(
        occurrence_id="occ-1", role="GROUP_KEY",
        raw_sql="NONEXISTENT_FN(order_date)", input_dialect="postgres",
        ast_json=None, output_alias="x",
    )
    bdes = _build_bound_derived_expressions(
        [occ], model_id="m1",
        physical_columns={"order_date"},
        physical_column_ids={"order_date": "col-order-date"},  # leaf WOULD resolve
    )
    assert bdes
    # rejection is set (unknown function) -> NO leaf id bound despite the resolvable name.
    assert bdes[0].proof_rejection is not None
    assert all(ref.column_id == "" for ref in bdes[0].inputs)


def test_partial_lineage_all_or_nothing_binding():
    """R2 F3: a multi-leaf expression with ONE unresolved (poisoned/absent) leaf must
    bind NO leaf ids at all — never a NON-EMPTY partial set that a same-name-derived
    manifest could match on the partial. All-or-nothing keeps the §7.3 cond.2
    comparison whole."""
    from src.semantic.binder import _build_bound_derived_expressions
    from src.ir.logical_query import ExpressionOccurrence

    # COALESCE over two columns (a KNOWN function -> no unknown-function rejection,
    # so this genuinely exercises the PARTIAL-lineage path, not the source-only
    # path). Only ONE leaf has a resolvable id; the other is absent (poisoned).
    occ = ExpressionOccurrence(
        occurrence_id="occ-1", role="GROUP_KEY",
        raw_sql="COALESCE(ship_date, order_date)", input_dialect="postgres",
        ast_json=None, output_alias="x",
    )
    bdes = _build_bound_derived_expressions(
        [occ], model_id="m1",
        physical_columns={"ship_date", "order_date"},
        # order_date resolves; ship_date is ABSENT (poisoned/ambiguous) -> partial.
        physical_column_ids={"order_date": "col-order-date"},
    )
    assert bdes
    # Known function, but not all leaves resolved -> withhold EVERY id (no partial
    # lineage presented). Confirm the rejection is NOT the unknown-function one, so
    # this test really covers the partial path.
    assert bdes[0].proof_rejection != "DERIVED_FUNCTION_UNKNOWN"
    assert all(ref.column_id == "" for ref in bdes[0].inputs)


def test_case_ambiguous_measure_names_force_source_no_mislabel():
    """R3 F1 (MED, wrong-number): two measures whose names differ ONLY in case
    (Margin / margin — both DB-legal, the uniqueness constraint is case-sensitive)
    fold to one lowercased key in the SELECT-walk's measure lookup. Last-writer-wins
    would serve ONE measure's stored component under the OTHER's alias. The walk must
    POISON the ambiguous lowercased name and route to SOURCE (same discipline as the
    leaf-id maps) — never a mislabelled component."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from shared.semantic.derived_expression import canonicalise_sql
    from src.routing.derived_measure_proof import SUM_OF_SUM as _S

    lq = parse_sql_to_ir(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(Margin) AS a, "
        "SUM(margin) AS b FROM orders GROUP BY DATE_TRUNC('month', order_date)",
        "m1",
    )
    fp = canonicalise_sql("DATE_TRUNC('MONTH', order_date)",
                          input_dialect=lq.input_dialect).fingerprint

    class _Ref:
        column_id = "col-ts"
        physical_column = "order_date"

    class _RBDE:
        expression_fingerprint = fp
        canonical_sql = "DATE_TRUNC('MONTH', order_date)"
        occurrence_ids = []
        inputs = [_Ref()]
        semantic_context = {}

    bq = _BQ(lq, resolved_measures=[
        _FakeMeasure("Margin", "Margin__sum", "sum"),
        _FakeMeasure("margin", "margin__sum", "sum"),
    ])
    bq.bound_derived_expressions = [_RBDE()]
    agg = _FakeAgg(
        grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
        columns=[
            _FakeAggColumn("Margin", "sum", "Margin__sum"),
            _FakeAggColumn("margin", "sum", "margin__sum"),
        ],
    )
    # Two DISTINCT measures collapsing to lowercased "margin" -> ambiguous plans.
    proof = DerivedServeProof(
        verdict=EXACT, artifact_id=str(agg.id),
        query_key_plans=[DerivedKeyPlan(query_key="m", plan=DIRECT_EXPRESSION_KEY,
                                        artifact_key_fingerprint=fp)],
        measure_plans=[MeasureRollupPlan("Margin", "sum", _S),
                       MeasureRollupPlan("margin", "sum", _S)],
    )
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_derived_exact(bound_query=bq, aggregate=agg, proof=proof,
                                  target_dialect="postgres")


def test_binder_ordinary_query_produces_no_derived_inputs_byte_identical():
    """Byte-identical: an ordinary (no function-grain) query records NO expression
    occurrences, so _build_bound_derived_expressions returns [] regardless of the
    id map — the F1 change touches only derived-expression leaves."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import _build_bound_derived_expressions

    lq = parse_sql_to_ir(
        "SELECT region AS r, SUM(revenue) AS rev FROM orders GROUP BY region", "m1",
    )
    assert lq.has_function_grain is False
    assert not lq.expression_occurrences
    bdes = _build_bound_derived_expressions(
        lq.expression_occurrences,
        model_id="m1",
        physical_columns={"region", "revenue"},
        physical_column_ids={"region": "col-region", "revenue": "col-rev"},
    )
    assert bdes == []


def test_select_walk_preserves_query_order_measure_before_key():
    """SELECT-walk: when the query projects the MEASURE before the KEY, the served
    SELECT keeps that order (measure column first) — parity for positional BI
    consumers. The old keys-then-measures reconstruction always emitted the key
    first, silently reordering columns."""
    bq, fp = _real_bq_and_fp(
        "SELECT SUM(revenue) AS rev, DATE_TRUNC('month', order_date) AS m "
        "FROM orders GROUP BY DATE_TRUNC('month', order_date)")
    agg = _FakeAgg(grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
                   columns=[_FakeAggColumn("revenue", "sum", "revenue__sum")])
    sql = rewrite_for_derived_exact(bound_query=bq, aggregate=agg,
                                    proof=_exact_proof(agg.id, fp), target_dialect="postgres")
    up = sql.upper()
    # Measure column appears BEFORE the key column in the projection.
    assert up.index("REVENUE__SUM") < up.index("ORDER_MONTH")
    assert "REV" in up and "GROUP BY" not in up


def test_select_walk_multiple_measures_each_under_own_alias_in_order():
    """SELECT-walk: two measures each serve under their OWN requested alias and in
    query order — the alias/order parity the measure-alias intake called out."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from shared.semantic.derived_expression import canonicalise_sql
    from src.routing.derived_measure_proof import SUM_OF_SUM as _S

    lq = parse_sql_to_ir(
        "SELECT DATE_TRUNC('month', order_date) AS m, SUM(revenue) AS total_rev, "
        "SUM(cost) AS total_cost FROM orders GROUP BY DATE_TRUNC('month', order_date)",
        "m1",
    )
    fp = canonicalise_sql("DATE_TRUNC('MONTH', order_date)",
                          input_dialect=lq.input_dialect).fingerprint

    class _Ref:
        column_id = "col-ts"
        physical_column = "order_date"

    class _RBDE:
        expression_fingerprint = fp
        canonical_sql = "DATE_TRUNC('MONTH', order_date)"
        occurrence_ids = []
        inputs = [_Ref()]
        semantic_context = {}

    bq = _BQ(lq, resolved_measures=[
        _FakeMeasure("revenue", "revenue__sum", "sum"),
        _FakeMeasure("cost", "cost__sum", "sum"),
    ])
    bq.bound_derived_expressions = [_RBDE()]
    agg = _FakeAgg(
        grain_keys=[{"expression_fingerprint": fp, "physical_column": "order_month"}],
        columns=[
            _FakeAggColumn("revenue", "sum", "revenue__sum"),
            _FakeAggColumn("cost", "sum", "cost__sum"),
        ],
    )
    proof = DerivedServeProof(
        verdict=EXACT, artifact_id=str(agg.id),
        query_key_plans=[DerivedKeyPlan(query_key="m", plan=DIRECT_EXPRESSION_KEY,
                                        artifact_key_fingerprint=fp)],
        measure_plans=[MeasureRollupPlan("revenue", "sum", _S),
                       MeasureRollupPlan("cost", "sum", _S)],
    )
    sql = rewrite_for_derived_exact(bound_query=bq, aggregate=agg, proof=proof,
                                    target_dialect="postgres")
    up = sql.upper()
    # Order: key, then total_rev, then total_cost — the query's SELECT order.
    assert up.index("ORDER_MONTH") < up.index("REVENUE__SUM") < up.index("COST__SUM")
    # Each measure under its own requested alias.
    assert "TOTAL_REV" in up and "TOTAL_COST" in up


def test_physical_key_resolved_by_key_id_not_name():
    """§3.4: an unchanged PHYSICAL key resolves its built column by canonical key
    id, never by logical name. A manifest whose physical_column differs from the
    logical name proves the resolution is id-based."""
    from src.rewrite.derived_exact import _resolve_key_physical

    agg = _FakeAgg(
        grain_keys=[{"key_id": "dim:dk", "physical_column": "built_region_col",
                     "source_dimension_id": "dk", "input_column_ids": ["col-region"]}],
        columns=[],
    )
    # Resolves by key id to the BUILT name, not the logical "region".
    assert _resolve_key_physical(agg, None, key_id="dim:dk") == "built_region_col"
    # A wrong key id resolves nothing (fail closed).
    assert _resolve_key_physical(agg, None, key_id="dim:other") is None


def test_producer_and_real_binder_yield_identical_ordered_leaf_ids():
    """§7.1 MANDATORY producer-derived contract, END TO END: the production build
    planner and the REAL parser -> binder path produce IDENTICAL ordered
    input_column_ids for the same expression. Uses the real parser + the real
    _build_bound_derived_expressions leaf binding (not a hand-built request)."""
    from shared.semantic.build_manifest_planner import build_grain_key_manifest
    from shared.semantic.grain_resolver import (
        ResolvedAggregateLayout, ResolvedGrainCol,
    )
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.semantic.binder import _build_bound_derived_expressions

    expr = "DATE_TRUNC('month', order_date)"
    col_id = "col-order-date"
    id_map = {"order_date": col_id}
    table_id = uuid.uuid4()

    # Build side (producer): grain-key lineage from the SAME expression.
    layout = ResolvedAggregateLayout(
        grain_cols=[ResolvedGrainCol(
            logical_name="m", dimension_id=uuid.uuid4(), source_table_id=table_id,
            source_column_name=None, physical_col_name="order_month",
            source_expression=expr,
        )],
        measure_cols=[],
    )
    build_key = build_grain_key_manifest(
        layout=layout, dimension_by_id={}, column_ids={(str(table_id), "order_date"): col_id},
    )[0]

    # Query side (real parser + binder), no deployed shape -> the name-map path,
    # which resolves leaves in the SAME canonical order as the producer.
    lq = parse_sql_to_ir(
        f"SELECT {expr} AS m FROM orders GROUP BY {expr}", "m1",
    )
    bdes = _build_bound_derived_expressions(
        lq.expression_occurrences, model_id="m1",
        physical_columns={"order_date"}, physical_column_ids=id_map,
    )
    query_leaf_ids = [ref.column_id for ref in bdes[0].inputs]

    # IDENTICAL ordered id tuples + identical build-time fingerprint.
    assert build_key.input_column_ids == query_leaf_ids == [col_id]
    assert build_key.expression_fingerprint == bdes[0].expression_fingerprint


def test_producer_binder_contract_two_same_named_relations_stay_distinct():
    """§7.1: two relations with the same column name resolve to DIFFERENT ids on
    both sides (the qualifier-aware leaf tuple keeps them distinct), so a
    cross-relation expression can never bind A's query to B's built key."""
    from shared.semantic.derived_expression import enumerate_canonical_leaves

    node = sqlglot.parse_one(
        "COALESCE(orders.amount, returns.amount)", read="postgres",
    )
    leaves = enumerate_canonical_leaves(node)
    # Same name, distinct qualifiers, both retained in order.
    assert (leaves[0].qualifier, leaves[0].name) == ("orders", "amount")
    assert (leaves[1].qualifier, leaves[1].name) == ("returns", "amount")
    assert len(leaves) == 2


# ---------------------------------------------------------------------------
# Fable R1 hardening: manifest kind/prefix poison + unprojected physical key.
# ---------------------------------------------------------------------------


def test_kind_prefix_disagreement_poisons_candidate():
    """§2.1: a dim:-prefixed key with kind=ARTIFACT_EXPRESSION (or carrying a
    fingerprint) poisons the candidate -> never EXACT."""
    agg = _FakeAgg(
        grain_keys=[{"key_id": "dim:d1", "kind": "ARTIFACT_EXPRESSION",
                     "physical_column": "c", "input_column_ids": ["col-a"]}],
        columns=[],
    )
    cm = build_candidate_manifest(agg=agg)
    assert cm.poisoned is True
    proof = build_serve_proof(
        query_keys=[QueryKeyRequest(logical_name="k", kind="PHYSICAL", key_id="dim:d1",
                                    input_column_ids=("col-a",))],
        measures=[], candidate=cm,
    )
    assert proof.verdict != EXACT


def test_dim_key_carrying_fingerprint_is_poisoned():
    agg = _FakeAgg(
        grain_keys=[{"key_id": "dim:d1", "kind": "PHYSICAL_COLUMN",
                     "expression_fingerprint": "fp-x", "physical_column": "c",
                     "input_column_ids": ["col-a"]}],
        columns=[],
    )
    assert build_candidate_manifest(agg=agg).poisoned is True


def test_unprojected_physical_group_key_still_carries_identity_in_mixed_tuple():
    """Fable R1 #9: in a mixed tuple (an expression key + one unchanged PHYSICAL
    key), a GROUP BY dimension NOT in SELECT still contributes its PHYSICAL
    identity (dim:<uuid> + (source_column_id,)) to the proof tuple via the
    sentinel ordinal — so the tuple is complete and the extra physical key can be
    exact-covered."""
    from src.ir.logical_query import BoundGroupKeyProjection

    bq = _derived_bound_query()
    bq.logical_query.grain = ["region"]
    # region is grouped (ordinal 0) but NOT projected -> sentinel-ordinal identity.
    bq.bound_group_key_projections = [BoundGroupKeyProjection(
        select_ordinal=-1, group_ordinal=0, kind="PHYSICAL",
        query_dimension_id="dim-region", column_id="col-region", key_id="dim:dim-region",
    )]
    keys = build_query_key_requests(bq)
    by_kind = {k.kind: k for k in keys}
    assert by_kind["EXPRESSION"].fingerprint == "fp-month"
    assert by_kind["PHYSICAL"].key_id == "dim:dim-region"
    assert by_kind["PHYSICAL"].input_column_ids == ("col-region",)


# ---------------------------------------------------------------------------
# Bug-7873c: _reproducible_bare_key_label folds an unquoted terminal per the parsed
# dialect (lower for PG/BigQuery, upper for Snowflake), not a hardcoded lower.
# ---------------------------------------------------------------------------


def test_bare_key_label_folds_lower_for_postgres():
    from src.rewrite.derived_exact import _reproducible_bare_key_label

    # Unquoted PostgreSQL identifier folds to lower case.
    assert _reproducible_bare_key_label(None, "Country_Name", None, "postgres") == "country_name"


def test_bare_key_label_folds_upper_for_snowflake():
    from src.rewrite.derived_exact import _reproducible_bare_key_label

    # Snowflake folds unquoted identifiers to UPPER case — the served label must
    # match what the source engine would have returned.
    assert _reproducible_bare_key_label(None, "Country_Name", None, "snowflake") == "COUNTRY_NAME"


def test_bare_key_label_explicit_alias_preserved_regardless_of_dialect():
    from src.rewrite.derived_exact import _reproducible_bare_key_label

    # An explicit alias is honoured exactly, no folding.
    assert _reproducible_bare_key_label(None, "x", "MyAlias", "snowflake") == "MyAlias"


def test_bare_key_label_quoted_terminal_preserved_exactly():
    from src.rewrite.derived_exact import _reproducible_bare_key_label

    # A simple quoted identifier is preserved exactly (dialect folding does not apply).
    assert _reproducible_bare_key_label(None, '"Country_Name"', None, "snowflake") == "Country_Name"
