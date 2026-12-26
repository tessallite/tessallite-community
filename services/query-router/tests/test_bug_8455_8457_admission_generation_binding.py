"""Bug-8455 + Bug-8457 — bind the execution-time cache guard to the ADMITTED
generation, and give the aggregate route the guard the pocket route already had.

Bug-8392 closed the pocket admission-to-scan race with an execution-time re-proof
plus a before/after generation stamp. Two holes survived it:

  * **Bug-8455 (pocket, admission-BINDING axis).** The pre-check re-proved
    whatever was LIVE. It could not compare against the generation the MATCHER
    admitted, because ``RouteDecision`` carried no admission-time stamp. The
    matcher's containment proof (``query subset-of pocket``) is deliberately not
    re-run at execution time, so a definition edit plus a COMPLETE refresh
    landing between the matcher's read and the pre-check passed every live check
    and served a row population the containment proof never covered — silently
    MISSING ROWS.

  * **Bug-8457 (aggregate, admission-to-SCAN axis).** The aggregate branch of
    ``execute_routed_query`` had NEITHER half — no re-proof, no stamp — while the
    pocket branch immediately above it had both. Same race class, on the path
    that serves far more production traffic, and with a worse outcome: a rebuild
    that changed the grain or the stored statistic under the same physical column
    names yields silently WRONG NUMBERS, not merely a missed acceleration.

Both are closed by the same three-part construction in
``routing/artifact_generation_guard``: admitted stamp on the decision, live
re-proof bound to it, before/after stamp across the scan.

Test escape: nothing asserted that the route decision carries what the matcher
admitted, and no test executed an AGGREGATE route against a definition whose live
row had moved on since admission. Guard: this file. Tier: T1.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, Mock, patch

import pytest
from asyncpg.exceptions import UndefinedTableError

from shared.db.models import AggregateDefinition, PocketDefinition
from shared.security.predicate_compiler import CompiledPredicate

from src.routing.aggregate_generation_guard import (
    AggregateBindingMismatchError,
    AggregateGenerationChangedError,
    aggregate_generation_of,
    assert_aggregate_route_admissible,
    observe_aggregate_generation,
)
from src.routing.aggregate_generation_guard import (
    assert_generation_unchanged as assert_aggregate_generation_unchanged,
)
from src.routing.artifact_generation_guard import (
    ArtifactGeneration,
    ArtifactGenerationChangedError,
)
from src.routing.pocket_generation_guard import (
    PocketGenerationChangedError,
    assert_pocket_route_admissible,
    pocket_generation_of,
)

import src.api.routed_execution as qr_routed_execution
import src.rewrite.query_rewriter as qr_query_rewriter

_VERSION = uuid.uuid4()
_TARGET_ID = uuid.uuid4()
_DEFINING_SQL = "SELECT * FROM payments WHERE region_code = 'NORTH'"


# ---------------------------------------------------------------------------
# Fakes (same shape as the Bug-8392 suite; kept local so neither file's harness
# constrains the other)
# ---------------------------------------------------------------------------

class _FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeDb:
    """Returns the queued rows in order, one per ``execute`` — each guard read
    issues exactly one statement."""

    def __init__(self, rows):
        self._rows = list(rows)
        self.executes = 0

    async def execute(self, _stmt):
        self.executes += 1
        row = self._rows.pop(0) if self._rows else None
        return _FakeResult(row)


def _bound(deployed=_VERSION, epoch=3):
    return types.SimpleNamespace(
        model=types.SimpleNamespace(
            id=uuid.uuid4(), project_id=uuid.uuid4(), slug="m",
            deployed_version_id=deployed, deploy_epoch=epoch,
        )
    )


def _compiled(columns=("region_code",)):
    return CompiledPredicate(
        sql_expression="region_code = 'NORTH'",
        active_rule_ids=("rule-1",),
        security_dimension_columns=tuple(columns),
        mapping_source_ids=(),
    )


# --- aggregate -------------------------------------------------------------

# Every aggregate build records both bindings (Bug-13642), so the default row
# carries complete ones. ``_bindings_prove_unchanged`` makes the live side match
# them for suites whose subject is another axis of the guard.
_STORAGE_BINDING = {
    "target_id": str(_TARGET_ID),
    "project_connection_id": "target-connection",
    "routing_fingerprint": "target-fingerprint",
}
_SOURCE_BINDING = {
    "model_id": "m-1",
    "source_connection_id": "source-connection",
    "source_connection_project_id": "source-project",
    "routing_fingerprint": "source-fingerprint",
}


@pytest.fixture
def _bindings_prove_unchanged():
    with patch(
        "shared.artifact_target_binding.resolve_target_binding_dict",
        AsyncMock(return_value=dict(_STORAGE_BINDING)),
    ), patch(
        "shared.artifact_target_binding.source_build_binding_matches_live",
        AsyncMock(return_value=True),
    ):
        yield


def _agg_row(
    *,
    run_id,
    status="fresh",
    table="agg_sales_by_region",
    schema="analytics",
    grain=("region_code", "order_month"),
    grain_physical_cols=None,
    built_version=_VERSION,
    built_epoch=3,
    binding=...,
    source_binding=...,
    target_id=None,
    model_id="m-1",
    is_stale=False,
):
    return types.SimpleNamespace(
        status=status,
        # Round-2 review finding 4: the guard cross-checks the recorded
        # binding's model against the LIVE row's, so the fixture must carry it.
        model_id=model_id,
        is_stale=is_stale,
        active_refresh_run_id=run_id,
        physical_table_name=table,
        target_schema=schema,
        target_id=target_id or _TARGET_ID,
        built_for_version_id=built_version,
        built_for_epoch=built_epoch,
        built_for_storage_binding=(
            dict(_STORAGE_BINDING) if binding is ... else binding
        ),
        # Bug-8602: the SOURCE half of the routing proof.
        built_for_source_binding=(
            dict(_SOURCE_BINDING) if source_binding is ... else source_binding
        ),
        grain=list(grain),
        grain_physical_cols=(
            list(grain_physical_cols) if grain_physical_cols else None
        ),
    )


def _agg_decision(agg_id, *, compiled=None, admitted=None):
    return types.SimpleNamespace(
        route_type="aggregate",
        aggregate_id=agg_id,
        pocket_id=None,
        rewritten_query=(
            'SELECT region_code, SUM(amount__sum) FROM "analytics"'
            '."agg_sales_by_region" GROUP BY region_code'
        ),
        target_dialect="postgres",
        security_compiled=compiled,
        admitted_generation=admitted,
    )


# --- pocket ----------------------------------------------------------------

def _pkt_row(*, run_id, status="fresh", table="pocket_cache", schema="public",
             target_id=None, model_id="m-1"):
    return types.SimpleNamespace(
        status=status,
        active_refresh_run_id=run_id,
        physical_table_name=table,
        target_schema=schema,
        target_id=target_id or _TARGET_ID,
        defining_sql=_DEFINING_SQL,
        row_manifest={
            "source_binding": {
                "model_id": model_id,
                "source_connection_id": "source-connection",
                "source_connection_project_id": "source-project",
                "routing_fingerprint": "source-fingerprint",
            },
        },
        built_for_version_id=_VERSION,
        built_for_epoch=3,
        model_id=model_id,
    )


def _pkt_decision(pocket_id, *, admitted=None):
    return types.SimpleNamespace(
        route_type="pocket",
        pocket_id=pocket_id,
        aggregate_id=None,
        rewritten_query=(
            'SELECT * FROM "public"."pocket_cache" WHERE region_code = \'NORTH\''
        ),
        target_dialect="postgres",
        security_compiled=None,
        admitted_generation=admitted,
    )


# ---------------------------------------------------------------------------
# Bug-8455 — the pocket admission BINDING
# ---------------------------------------------------------------------------


class TestPocketAdmissionBinding:
    @pytest.fixture(autouse=True)
    def _source_binding_matches_live(self):
        """Keep generation tests on their intended axis.

        The dedicated pocket source-binding suite supplies the real binding
        cases; these fixtures model a complete, matching persisted source
        binding so a source guard does not pre-empt the admission assertion.
        """
        with patch(
            "shared.artifact_target_binding.source_build_binding_matches_live",
            AsyncMock(return_value=True),
        ):
            yield

    @pytest.mark.asyncio
    async def test_refresh_between_admission_and_pre_check_is_refused(self):
        """THE Bug-8455 case. Every live check still passes — the pocket is
        ``fresh``, in the same place, built for the deployed version — because a
        COMPLETE refresh restored all of that. Only the run id moved, and only
        the admitted stamp can see it. Before the binding this was accepted and
        served a slice the matcher's containment proof never covered."""
        admitted_run, live_run = uuid.uuid4(), uuid.uuid4()
        pid = uuid.uuid4()
        admitted = pocket_generation_of(_pkt_row(run_id=admitted_run))
        db = _FakeDb([_pkt_row(run_id=live_run)])

        with pytest.raises(PocketGenerationChangedError) as exc:
            await assert_pocket_route_admissible(
                db, bound=_bound(), decision=_pkt_decision(pid, admitted=admitted),
            )
        assert "between the route decision and its execution" in str(exc.value)

    @pytest.mark.asyncio
    async def test_same_generation_is_admitted(self):
        run_id = uuid.uuid4()
        pid = uuid.uuid4()
        admitted = pocket_generation_of(_pkt_row(run_id=run_id))
        db = _FakeDb([_pkt_row(run_id=run_id)])

        gen = await assert_pocket_route_admissible(
            db, bound=_bound(), decision=_pkt_decision(pid, admitted=admitted),
        )
        assert gen == admitted
    @pytest.mark.asyncio
    async def test_absent_binding_keeps_the_bug_8392_behaviour(self):
        """A decision without an admitted-generation stamp keeps live re-proof.

        The persisted pocket fixture still carries the required source binding;
        only the Bug-8455 admission-binding axis is intentionally absent.
        """
        run_id = uuid.uuid4()
        db = _FakeDb([_pkt_row(run_id=run_id)])
        gen = await assert_pocket_route_admissible(
            db, bound=_bound(), decision=_pkt_decision(uuid.uuid4(), admitted=None),
        )
        assert gen.status == "fresh"

    @pytest.mark.asyncio
    async def test_seeded_pocket_with_no_run_pointer_is_not_false_refused(self):
        """A validly bound pocket with no run pointer has a stable stamp."""
        db = _FakeDb([_pkt_row(run_id=None)])
        admitted = pocket_generation_of(_pkt_row(run_id=None))
        gen = await assert_pocket_route_admissible(
            db, bound=_bound(),
            decision=_pkt_decision(uuid.uuid4(), admitted=admitted),
        )
        assert gen == admitted


# ---------------------------------------------------------------------------
# Bug-8457 — the aggregate guard
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("_bindings_prove_unchanged")
class TestAggregatePreScanReproof:
    @pytest.mark.asyncio
    async def test_admissible_aggregate_returns_its_generation(self):
        run_id = uuid.uuid4()
        db = _FakeDb([_agg_row(run_id=run_id)])
        gen = await assert_aggregate_route_admissible(
            db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
        )
        assert gen == ArtifactGeneration(
            status="fresh",
            active_refresh_run_id=str(run_id),
            physical_table_name="agg_sales_by_region",
            target_schema="analytics",
            target_id=str(_TARGET_ID),
        )

    @pytest.mark.asyncio
    async def test_deleted_aggregate_is_refused(self):
        db = _FakeDb([None])
        with pytest.raises(AggregateGenerationChangedError, match="no longer exists"):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )

    @pytest.mark.parametrize("status", ["pending", "disabled", "retired", "stale"])
    @pytest.mark.asyncio
    async def test_non_active_status_is_refused(self, status):
        """A rebuild in flight has already committed ``active -> pending`` via
        the Bug-7903 guard, so this is the primary in-flight detector."""
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), status=status)])
        with pytest.raises(AggregateGenerationChangedError, match="no longer fresh"):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )

    @pytest.mark.asyncio
    async def test_aggregate_staled_after_admission_is_refused(self):
        """Bug-8250 R2: ``is_stale`` is a hard matcher refusal, so admitting a
        row that was staled between admission and execution serves data the
        matcher itself would have declined a moment later.

        The status leg cannot stand in for it: the source-schema drift sweep and
        a superseded-build completion both set ONLY this flag, leaving
        ``status="fresh"`` and ``active_refresh_run_id`` untouched.
        """
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), is_stale=True)])
        with pytest.raises(AggregateGenerationChangedError, match="marked stale"):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )

    @pytest.mark.asyncio
    async def test_relocated_table_is_refused(self):
        """A rebuild that re-bound the location BEFORE the pre-check would
        otherwise leave us proving one table and scanning another. The route's
        plan (its admitted stamp) records where it reads; the SQL text is never
        inspected (Bug-14119)."""
        run_id = uuid.uuid4()
        admitted = aggregate_generation_of(_agg_row(run_id=run_id))
        db = _FakeDb([_agg_row(run_id=run_id, table="agg_sales_v2")])
        with pytest.raises(
            AggregateGenerationChangedError,
            match="between the route decision and its execution",
        ):
            await assert_aggregate_route_admissible(
                db, bound=_bound(),
                decision=_agg_decision(uuid.uuid4(), admitted=admitted),
            )

    @pytest.mark.asyncio
    async def test_aggregate_without_a_recorded_storage_binding_is_refused(self):
        """Bug-13642: an aggregate that recorded no storage binding cannot prove
        which database its table lives on, so the scan is refused as a proved
        mismatch (which demotes it for a rebuild that records the binding)."""
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), binding=None)])
        with pytest.raises(AggregateBindingMismatchError):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
                target=types.SimpleNamespace(id=_TARGET_ID, target_type="postgresql", config={}),
                conn=types.SimpleNamespace(connection_type="postgresql", config={}),
            )

    @pytest.mark.asyncio
    async def test_build_for_another_deployed_version_is_refused(self):
        db = _FakeDb(
            [_agg_row(run_id=uuid.uuid4(), built_version=uuid.uuid4())]
        )
        with pytest.raises(
            AggregateGenerationChangedError, match="different deployed model"
        ):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )

    @pytest.mark.asyncio
    async def test_undeployed_model_skips_the_version_binding_check(self):
        """Mirrors the matcher: the build-binding gate only applies once the
        model has a deployed pointer."""
        db = _FakeDb(
            [_agg_row(run_id=uuid.uuid4(), built_version=None, built_epoch=None)]
        )
        gen = await assert_aggregate_route_admissible(
            db, bound=_bound(deployed=None, epoch=0),
            decision=_agg_decision(uuid.uuid4()),
        )
        assert gen.status == "fresh"

    @pytest.mark.asyncio
    async def test_rebuild_dropping_a_security_column_is_refused(self):
        """Wrong-numbers/fail-closed leg: the injected predicate references a
        grain column the live build no longer carries."""
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), grain=("order_month",))])
        with pytest.raises(
            AggregateGenerationChangedError, match="row-security-safe"
        ):
            await assert_aggregate_route_admissible(
                db, bound=_bound(),
                decision=_agg_decision(uuid.uuid4(), compiled=_compiled()),
            )

    @pytest.mark.asyncio
    async def test_rls_safe_aggregate_still_serves(self):
        """Control: the RLS re-proof must not refuse a live build that still
        carries every security column."""
        db = _FakeDb([_agg_row(run_id=uuid.uuid4())])
        gen = await assert_aggregate_route_admissible(
            db, bound=_bound(),
            decision=_agg_decision(uuid.uuid4(), compiled=_compiled()),
        )
        assert gen.status == "fresh"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("semantic_grain,safe", [("region", False), ("customer_region", True)])
    async def test_live_grain_reproof_uses_secured_dimension_identity(self, semantic_grain, safe):
        """Bug-12059: a fresh generation cannot certify a different field."""
        compiled = CompiledPredicate(
            sql_expression="region = 'A'", active_rule_ids=("rule",),
            security_dimension_columns=("region",),
            security_dimension_bindings=(("customer_region", "region", ""),),
        )
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), grain=(semantic_grain,),
                               grain_physical_cols=("stored_region",))])
        decision = _agg_decision(uuid.uuid4(), compiled=compiled)
        if safe:
            assert (await assert_aggregate_route_admissible(db, bound=_bound(), decision=decision)).status == "fresh"
        else:
            with pytest.raises(AggregateGenerationChangedError, match="row-security-safe"):
                await assert_aggregate_route_admissible(db, bound=_bound(), decision=decision)

    @pytest.mark.asyncio
    async def test_unusable_recorded_storage_binding_is_refused(self):
        """A recorded binding with no routing fingerprint cannot say which
        database its table lives on."""
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), binding={"target_id": "x"})])
        with pytest.raises(
            AggregateGenerationChangedError, match="different target connection"
        ):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
                target=types.SimpleNamespace(id=_TARGET_ID, target_type="postgresql", config={}),
                conn=types.SimpleNamespace(connection_type="postgresql", config={}),
            )

    @pytest.mark.asyncio
    async def test_legacy_mismatched_bigquery_target_is_refused_before_grain_proof(self):
        db = _FakeDb([_agg_row(run_id=uuid.uuid4())])
        target = types.SimpleNamespace(
            id=_TARGET_ID,
            target_type="postgresql",
            config={"dataset": "analytics"},
        )
        conn = types.SimpleNamespace(
            connection_type="bigquery",
            config={"project_id": "connection-project"},
            encrypted_credentials=None,
        )
        with pytest.raises(AggregateGenerationChangedError, match="unsafe legacy"):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
                target=target, conn=conn,
            )


class TestAggregateSourceBindingReproof:
    """Bug-8602 — the aggregate must also still be reading the database it was
    BUILT FROM.

    A cross-database aggregate (source connection A, target connection B) has no
    ``DataTarget`` on A at all, so the storage binding is structurally silent
    about it. If A is re-pointed, the cached rows came from a database the model
    no longer reads while the source-route fallback for the same question reads
    the new one — two routes, two answers, no error.

    Only the DB-reading layer (``current_source_build_binding``) is stubbed
    here. The recorded-dict handling, the fail-closed comparison and the guard's
    refusal path all execute exactly as in production.
    """

    _RECORDED = {
        "model_id": "m-1",
        "source_connection_id": "conn-a",
        "source_connection_project_id": "proj-1",
        "routing_fingerprint": "fp-old",
    }

    @staticmethod
    def _live(monkeypatch, *, binding=None, raises=False):
        from shared import artifact_target_binding as atb

        async def _fake(_db, _model_id, **_kw):
            if raises:
                raise RuntimeError("source unresolvable")
            return binding

        monkeypatch.setattr(atb, "current_source_build_binding", _fake)

    @pytest.mark.asyncio
    async def test_moved_source_endpoint_is_refused(self, monkeypatch):
        """THE Bug-8602 case: same connection id, different endpoint."""
        from shared.artifact_target_binding import ArtifactSourceBuildBinding

        self._live(
            monkeypatch,
            binding=ArtifactSourceBuildBinding("m-1", "conn-a", "proj-1", "fp-new"),
        )
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), source_binding=self._RECORDED)])
        with pytest.raises(
            AggregateGenerationChangedError, match="different source database"
        ):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )

    @pytest.mark.asyncio
    async def test_datasource_repointed_to_another_connection_is_refused(
        self, monkeypatch
    ):
        from shared.artifact_target_binding import ArtifactSourceBuildBinding

        self._live(
            monkeypatch,
            binding=ArtifactSourceBuildBinding("m-1", "conn-b", "proj-1", "fp-old"),
        )
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), source_binding=self._RECORDED)])
        with pytest.raises(AggregateGenerationChangedError):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )

    @pytest.mark.asyncio
    async def test_connection_that_moved_project_is_refused(self, monkeypatch):
        """Bug-5325 parity at serve time (round-1 review finding 2).

        The endpoint is byte-identical and the connection id is unchanged; only
        the connection's PROJECT moved. A rebuild would now be refused outright
        by ``assert_connection_in_project``, so the cached answer must not keep
        serving either.
        """
        from shared.artifact_target_binding import ArtifactSourceBuildBinding

        self._live(
            monkeypatch,
            binding=ArtifactSourceBuildBinding(
                "m-1", "conn-a", "proj-2", "fp-old"
            ),
        )
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), source_binding=self._RECORDED)])
        with pytest.raises(AggregateGenerationChangedError):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )

    @pytest.mark.asyncio
    async def test_a_binding_missing_the_project_leg_is_refused(self, monkeypatch):
        """A record written by an older binding version cannot prove the
        isolation leg. Refused WITHOUT a live read."""
        called = []
        from shared import artifact_target_binding as atb

        async def _fake(_db, _model_id, **_kw):
            called.append(1)
            return None

        monkeypatch.setattr(atb, "current_source_build_binding", _fake)
        legacy = {
            "model_id": "m-1", "source_connection_id": "conn-a",
            "routing_fingerprint": "fp-old",
        }
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), source_binding=legacy)])
        with pytest.raises(AggregateGenerationChangedError):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )
        assert not called

    @pytest.mark.asyncio
    async def test_a_binding_naming_another_model_is_refused(self, monkeypatch):
        """Round-2 review finding 4. The binding is self-contained by design —
        it names its own model — so a binding left behind from a different
        model would send the guard to resolve the WRONG model's source and then
        approve. Refuse without a live read."""
        called = []
        from shared import artifact_target_binding as atb

        async def _fake(_db, _model_id, **_kw):
            called.append(1)
            return None

        monkeypatch.setattr(atb, "current_source_build_binding", _fake)
        db = _FakeDb([
            _agg_row(
                run_id=uuid.uuid4(),
                model_id="m-2",
                source_binding=self._RECORDED,
            )
        ])
        with pytest.raises(AggregateGenerationChangedError):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )
        assert not called

    @pytest.mark.asyncio
    async def test_unchanged_source_still_serves(self, monkeypatch):
        """Control: the source re-proof must not refuse an unchanged build, or
        it would silently drop every aggregate route to source."""
        from shared.artifact_target_binding import ArtifactSourceBuildBinding

        self._live(
            monkeypatch,
            binding=ArtifactSourceBuildBinding("m-1", "conn-a", "proj-1", "fp-old"),
        )
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), source_binding=self._RECORDED)])
        gen = await assert_aggregate_route_admissible(
            db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
        )
        assert gen.status == "fresh"

    @pytest.mark.asyncio
    async def test_unresolvable_live_source_is_refused(self, monkeypatch):
        """Fail closed: an unprovable source identity is not a servable one."""
        self._live(monkeypatch, raises=True)
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), source_binding=self._RECORDED)])
        with pytest.raises(AggregateGenerationChangedError):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )

    @pytest.mark.asyncio
    async def test_model_with_no_resolvable_source_is_refused(self, monkeypatch):
        """``None`` means no source connection or a multi-source model — both
        states a build refuses, so neither may prove a cached build."""
        self._live(monkeypatch, binding=None)
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), source_binding=self._RECORDED)])
        with pytest.raises(AggregateGenerationChangedError):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )

    @pytest.mark.asyncio
    async def test_unusable_recorded_source_binding_is_refused(self, monkeypatch):
        """A recorded binding with no fingerprint cannot say which database its
        rows came from. Refused WITHOUT a live read (which must not even be
        attempted on an unusable record)."""
        called = []
        from shared import artifact_target_binding as atb

        async def _fake(_db, _model_id, **_kw):
            called.append(1)
            return None

        monkeypatch.setattr(atb, "current_source_build_binding", _fake)
        db = _FakeDb([
            _agg_row(run_id=uuid.uuid4(), source_binding={"model_id": "m-1"})
        ])
        with pytest.raises(AggregateGenerationChangedError):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )
        assert not called

    @pytest.mark.asyncio
    async def test_aggregate_without_a_recorded_source_binding_is_refused(
        self, monkeypatch
    ):
        """Bug-13642: every aggregate build records its source binding, so one
        without it cannot prove which database its rows came from. It is
        refused as a proved mismatch, without a live source resolution."""
        called = []
        from shared import artifact_target_binding as atb

        async def _fake(_db, _model_id, **_kw):
            called.append(1)
            return None

        monkeypatch.setattr(atb, "current_source_build_binding", _fake)
        db = _FakeDb([_agg_row(run_id=uuid.uuid4(), source_binding=None)])
        with pytest.raises(AggregateBindingMismatchError):
            await assert_aggregate_route_admissible(
                db, bound=_bound(), decision=_agg_decision(uuid.uuid4()),
            )
        assert not called


@pytest.mark.usefixtures("_bindings_prove_unchanged")
class TestAggregateAdmissionBinding:
    @pytest.mark.asyncio
    async def test_rebuild_between_admission_and_pre_check_is_refused(self):
        """THE Bug-8457 case. A complete rebuild restores ``active``, the same
        location and the same deployed-version binding, so every live check
        passes; only the run id moved. Without the admitted stamp the query is
        served from a generation whose grain/statistics were never matched."""
        admitted_run, live_run = uuid.uuid4(), uuid.uuid4()
        admitted = aggregate_generation_of(_agg_row(run_id=admitted_run))
        db = _FakeDb([_agg_row(run_id=live_run)])

        with pytest.raises(AggregateGenerationChangedError) as exc:
            await assert_aggregate_route_admissible(
                db, bound=_bound(),
                decision=_agg_decision(uuid.uuid4(), admitted=admitted),
            )
        assert "between the route decision and its execution" in str(exc.value)

    @pytest.mark.asyncio
    async def test_same_generation_is_admitted(self):
        run_id = uuid.uuid4()
        admitted = aggregate_generation_of(_agg_row(run_id=run_id))
        db = _FakeDb([_agg_row(run_id=run_id)])
        gen = await assert_aggregate_route_admissible(
            db, bound=_bound(),
            decision=_agg_decision(uuid.uuid4(), admitted=admitted),
        )
        assert gen == admitted


class TestAggregatePostScanStamp:
    def _gen(self, run_id, **over):
        base = dict(
            status="fresh",
            active_refresh_run_id=str(run_id),
            physical_table_name="agg_sales_by_region",
            target_schema="analytics",
            target_id=str(_TARGET_ID),
        )
        base.update(over)
        return ArtifactGeneration(**base)

    def test_unchanged_generation_passes(self):
        run_id = uuid.uuid4()
        assert_aggregate_generation_unchanged(
            self._gen(run_id), self._gen(run_id), aggregate_id="a"
        )

    @pytest.mark.parametrize(
        "field,value",
        [
            ("status", "pending"),
            ("physical_table_name", "agg_sales_v2"),
            ("target_schema", "analytics_eu"),
            pytest.param("target_id", str(uuid.uuid4()), id="target_id-changed"),
        ],
    )
    def test_any_field_moving_across_the_scan_discards_the_result(self, field, value):
        run_id = uuid.uuid4()
        with pytest.raises(AggregateGenerationChangedError, match="while its query"):
            assert_aggregate_generation_unchanged(
                self._gen(run_id), self._gen(run_id, **{field: value}),
                aggregate_id="a",
            )

    def test_new_run_id_across_the_scan_discards_the_result(self):
        with pytest.raises(AggregateGenerationChangedError):
            assert_aggregate_generation_unchanged(
                self._gen(uuid.uuid4()), self._gen(uuid.uuid4()), aggregate_id="a",
            )

    def test_vanished_row_across_the_scan_discards_the_result(self):
        with pytest.raises(AggregateGenerationChangedError):
            assert_aggregate_generation_unchanged(
                self._gen(uuid.uuid4()), None, aggregate_id="a",
            )

    @pytest.mark.asyncio
    async def test_read_returns_none_for_a_deleted_aggregate(self):
        assert await observe_aggregate_generation(_FakeDb([None]), "a") is None


# ---------------------------------------------------------------------------
# Shared-primitive wiring: the two guards must stay one mechanism, and every
# production route-decision site must populate the stamp.
# ---------------------------------------------------------------------------

def _is_route_decision(func) -> bool:
    """Match both ``RouteDecision(...)`` and ``mod.RouteDecision(...)``.

    Deep-review finding 8: a bare-name-only match is a blind spot — an
    attribute-form construction anywhere in the service would be invisible to
    the enumeration guard, which is precisely the "the verification tool's own
    enumeration logic has a blind spot" category CLAUDE.md asks reviewers to
    hunt. None exist today; this keeps it that way.
    """
    import ast

    if isinstance(func, ast.Name):
        return func.id == "RouteDecision"
    if isinstance(func, ast.Attribute):
        return func.attr == "RouteDecision"
    return False


class TestSharedPrimitiveWiring:
    def test_both_errors_share_one_recovery_type(self):
        """``execute_with_observation`` and the member-discovery path catch the
        BASE error, so a new artifact kind inherits the recovery automatically
        instead of escaping as a 502."""
        assert issubclass(PocketGenerationChangedError, ArtifactGenerationChangedError)
        assert issubclass(
            AggregateGenerationChangedError, ArtifactGenerationChangedError
        )

    def test_the_stamp_is_one_type_for_both_kinds(self):
        run_id = uuid.uuid4()
        pkt = pocket_generation_of(_pkt_row(run_id=run_id, table="t", schema="s"))
        agg = aggregate_generation_of(
            _agg_row(run_id=run_id, table="t", schema="s", status="fresh")
        )
        assert type(pkt) is type(agg) is ArtifactGeneration
        assert pkt == agg

    # Sites that build a cache-typed RouteDecision WITHOUT an admitted
    # generation, each with the reason it is sound. Anything not on this list
    # must carry the stamp. Keyed by (module suffix, function) so moving a site
    # re-opens the question rather than silently inheriting an exemption.
    #
    # This allow-list is the fail-CLOSED half of the enumeration guard: an
    # unrecognised site is a FAILURE, never a pass. CLAUDE.md calls out
    # "the verification tool's own enumeration logic has a blind spot" as a
    # first-class finding category, and the first version of this guard had
    # exactly that — it scanned ``routing/router`` alone, so a cache-serving
    # decision built anywhere else in the service would not have been seen.
    _STAMP_EXEMPT = {
        # Result-cache HIT reconstructions. These never reach
        # ``execute_routed_query`` — they exist only to feed
        # ``_result_freshness`` and ``record_query_success`` with the
        # route_type/artifact id the ORIGINAL execution used. No scan happens,
        # so there is no admission-to-scan window to bind.
        ("api/query_result_freshness.py", "_cached_response_with_current_freshness"),
        ("api/query_success_log.py", "record_query_cache_hit"),
    }

    @staticmethod
    def _cannot_reach_a_cache_scan(kw) -> bool:
        """True when the decision hard-codes BOTH artifact ids to None.

        ``execute_routed_query`` enters its aggregate branch only on
        ``route_type == "aggregate" and decision.aggregate_id`` (and the pocket
        branch likewise), so a decision that literally passes
        ``aggregate_id=None, pocket_id=None`` can never scan a cache table
        whatever its route_type resolves to. Deriving the exemption from the
        SAME condition the executor branches on makes it self-maintaining —
        unlike a name-keyed entry, it cannot go stale when a function is
        renamed, and it tightens automatically if the executor's condition is
        ever changed to not require an id.
        """
        import ast

        def _is_none(name):
            node = kw.get(name)
            return isinstance(node, ast.Constant) and node.value is None

        return _is_none("aggregate_id") and _is_none("pocket_id")

    def test_every_cache_serving_route_decision_populates_the_stamp(self):
        """The binding is only worth anything if the PRODUCTION creation sites
        set it. Any cache-typed ``RouteDecision`` anywhere in the query-router
        must carry an ``admitted_generation`` or be explicitly exempted above,
        or the guard silently degrades to the live-only re-proof for that path —
        the exact blind spot Bug-8455 was.
        """
        import ast
        import pathlib

        import src

        root = pathlib.Path(src.__file__).resolve().parent
        unbound: list[str] = []
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:  # pragma: no cover - defensive
                continue
            # Map each node to its INNERMOST enclosing function. ``ast.walk``
            # is breadth-first, so a plain ``setdefault`` would attribute a
            # call inside a nested function to the OUTER one and could mis-key
            # an exemption (deep-review finding 8). Walking outer-to-inner and
            # overwriting gives the innermost name.
            enclosing: dict[int, str] = {}

            def _assign(node, name):
                for sub in ast.iter_child_nodes(node):
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _assign(sub, sub.name)
                    else:
                        enclosing[id(sub)] = name
                        _assign(sub, name)

            for fn in ast.iter_child_nodes(tree):
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _assign(fn, fn.name)
                else:
                    _assign(fn, "<module>")
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call)
                        and _is_route_decision(node.func)):
                    continue
                kw = {k.arg: k.value for k in node.keywords}
                route_type = kw.get("route_type")
                # A non-literal route_type (a variable) is NOT assumed safe:
                # it may resolve to "aggregate"/"pocket" at runtime, so it must
                # be exempted explicitly like any other unstamped site.
                literal_cache = (
                    isinstance(route_type, ast.Constant)
                    and route_type.value in ("aggregate", "pocket")
                )
                dynamic = not isinstance(route_type, ast.Constant)
                if not (literal_cache or dynamic):
                    continue
                if "admitted_generation" in kw:
                    continue
                if self._cannot_reach_a_cache_scan(kw):
                    continue
                key = (rel, enclosing.get(id(node), "<module>"))
                if key in self._STAMP_EXEMPT:
                    continue
                unbound.append(f"{rel}:{node.lineno} in {key[1]}()")
        assert unbound == [], (
            "cache-serving RouteDecision(s) with no admitted_generation and no "
            f"documented exemption: {unbound}. The execution guard would "
            "re-prove whatever is live instead of the admitted build."
        )

    def test_the_exemptions_still_point_at_real_sites(self):
        """A stale exemption is a silent hole: the site it excused could be
        renamed or moved and a NEW unstamped site take its place."""
        import ast
        import pathlib

        import src

        root = pathlib.Path(src.__file__).resolve().parent
        live: set[tuple[str, str]] = set()
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:  # pragma: no cover - defensive
                continue
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for sub in ast.walk(fn):
                    if isinstance(sub, ast.Call) and _is_route_decision(sub.func):
                        live.add((rel, fn.name))
        stale = sorted(self._STAMP_EXEMPT - live)
        assert stale == [], f"exemptions no longer match a real site: {stale}"

    def test_the_enumeration_guard_can_actually_see_a_gap(self):
        """Coverage-tool blind-spot check (CLAUDE.md): prove the AST scan above
        FAILS on an unbound site rather than silently finding nothing."""
        import ast

        src = (
            "def f():\n"
            "    return RouteDecision(route_type='aggregate', aggregate_id=x)\n"
        )
        tree = ast.parse(src)
        found = [
            n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and getattr(n.func, "id", None) == "RouteDecision"
            and any(
                k.arg == "route_type" and isinstance(k.value, ast.Constant)
                and k.value.value in ("aggregate", "pocket")
                for k in n.keywords
            )
            and "admitted_generation" not in {k.arg for k in n.keywords}
        ]
        assert found == [2]


# ---------------------------------------------------------------------------
# Through the REAL execution chokepoint (execute_routed_query)
#
# The guard being correct in isolation is not the property that matters: the
# aggregate branch previously had no guard call at all, so a unit-level guard
# test would pass while production stayed exposed. These exercise the real
# ``routes.execute_routed_query`` aggregate branch.
# ---------------------------------------------------------------------------

from unittest.mock import AsyncMock, patch  # noqa: E402

from src.api import routes as routes_mod  # noqa: E402


class _AggExecDb(_FakeDb):
    """Adds the ORM ``get`` calls ``execute_routed_query`` makes."""

    def __init__(self, rows, aggregate, target):
        super().__init__(rows)
        self._aggregate = aggregate
        self._target = target

    async def get(self, cls, key):
        if cls.__name__ == "AggregateDefinition":
            return self._aggregate
        if cls.__name__ == "DataTarget":
            return self._target
        return None


def _exec_aggregate(run_id):
    return types.SimpleNamespace(
        id=uuid.uuid4(), target_id=_TARGET_ID,
        physical_table_name="agg_sales_by_region", target_schema="analytics",
        active_refresh_run_id=run_id, status="fresh",
    )


def _exec_target():
    return types.SimpleNamespace(
        id=_TARGET_ID, project_connection_id=uuid.uuid4(),
        target_type="postgresql",
        config={"schema": "analytics"},
    )


def _exec_connection():
    return types.SimpleNamespace(connection_type="postgresql", config={})


@pytest.mark.asyncio
@pytest.mark.usefixtures("_bindings_prove_unchanged")
async def test_aggregate_execution_returns_rows_when_the_generation_holds():
    run_id = uuid.uuid4()
    agg = _exec_aggregate(run_id)
    target = _exec_target()
    db = _AggExecDb([_agg_row(run_id=run_id), _agg_row(run_id=run_id)], agg, target)
    decision = _agg_decision(
        agg.id, admitted=aggregate_generation_of(_agg_row(run_id=run_id))
    )

    with patch('shared.connection_scope.resolve_endpoint_connection', AsyncMock(return_value=_exec_connection())), patch('src.execution.dispatcher.execute_on_connection', AsyncMock(return_value=([{'region_code': 'NORTH'}], 10, ['region_code']))):
        rows, _bytes, cols, endpoint = await routes_mod.execute_routed_query(
            _bound(), decision, db
        )

    assert rows == [{"region_code": "NORTH"}]
    assert cols == ["region_code"]
    assert endpoint is target


@pytest.mark.asyncio
@pytest.mark.parametrize("scan_error", [
    None,
    UndefinedTableError('relation "agg_sales_by_region" does not exist'),
])
@pytest.mark.usefixtures("_bindings_prove_unchanged")
async def test_aggregate_execution_refuses_a_generation_replaced_mid_scan(scan_error):
    """Refuse a replaced generation even when the old table is gone (Bug-13636, Bug-17683)."""
    run_id = uuid.uuid4()
    agg = _exec_aggregate(run_id)
    db = _AggExecDb(
        [_agg_row(run_id=run_id), _agg_row(run_id=uuid.uuid4())],
        agg, _exec_target(),
    )
    decision = _agg_decision(agg.id)
    scan = AsyncMock(
        return_value=([{"region_code": "NORTH", "amount": 999}], 10, ["region_code", "amount"]),
        side_effect=scan_error,
    )

    with (
        patch("shared.connection_scope.resolve_endpoint_connection", AsyncMock(return_value=_exec_connection())),
        patch("src.execution.dispatcher.execute_on_connection", scan),
        pytest.raises(AggregateGenerationChangedError),
    ):
        await routes_mod.execute_routed_query(_bound(), decision, db)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_bindings_prove_unchanged")
async def test_aggregate_execution_refuses_before_scanning_an_unproven_build():
    """A rebuild that completed BEFORE the scan started is caught by the
    pre-check, so no query is ever sent to the aggregate table."""
    agg = _exec_aggregate(uuid.uuid4())
    db = _AggExecDb(
        [_agg_row(run_id=uuid.uuid4(), status="pending")], agg, _exec_target()
    )
    decision = _agg_decision(agg.id)

    exec_mock = AsyncMock(return_value=([], 0, []))
    with patch('shared.connection_scope.resolve_endpoint_connection', AsyncMock(return_value=_exec_connection())), patch('src.execution.dispatcher.execute_on_connection', exec_mock):
        with pytest.raises(AggregateGenerationChangedError):
            await routes_mod.execute_routed_query(_bound(), decision, db)

    exec_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_bindings_prove_unchanged")
async def test_aggregate_execution_refuses_a_generation_the_matcher_never_admitted():
    """Bug-8457's admission-binding half, through the real chokepoint: the live
    aggregate is perfectly healthy and passes every live gate, but it is not the
    build the matcher's grain/measure coverage proof was made against."""
    agg = _exec_aggregate(uuid.uuid4())
    live_run = uuid.uuid4()
    db = _AggExecDb([_agg_row(run_id=live_run)], agg, _exec_target())
    decision = _agg_decision(
        agg.id, admitted=aggregate_generation_of(_agg_row(run_id=uuid.uuid4()))
    )

    exec_mock = AsyncMock(return_value=([], 0, []))
    with patch('shared.connection_scope.resolve_endpoint_connection', AsyncMock(return_value=_exec_connection())), patch('src.execution.dispatcher.execute_on_connection', exec_mock):
        with pytest.raises(AggregateGenerationChangedError):
            await routes_mod.execute_routed_query(_bound(), decision, db)

    exec_mock.assert_not_awaited()


class TestStorageBindingProducerConsumerParity:
    """Deep-review finding 12. ``_binding_matches`` compares a fingerprint
    RECORDED by the optimizer/scheduler process against one RE-DERIVED here in
    the query-router process. If those two ever computed it differently, EVERY
    aggregate carrying a recorded binding would be refused and all aggregate
    acceleration would silently collapse to source — a total, invisible
    performance regression on the highest-traffic route.

    They cannot diverge because both sides funnel through ONE helper. That is a
    structural property, so it is pinned structurally rather than left to a
    live probe.
    """

    def test_the_producer_captures_through_the_same_helper_the_guard_reads(self):
        import inspect

        from shared import artifact_target_binding as atb

        producer_src = inspect.getsource(atb.capture_target_build_binding)
        assert "resolve_target_binding_dict(" in producer_src, (
            "the build-time capture no longer routes through "
            "resolve_target_binding_dict; the serve-time guard re-derives with "
            "that helper, so the two would compute different fingerprints and "
            "refuse every aggregate"
        )

        from src.routing import aggregate_generation_guard as agg_guard
        from src.routing import pocket_generation_guard as pkt_guard

        for mod in (agg_guard, pkt_guard):
            guard_src = inspect.getsource(mod._binding_matches)
            assert "resolve_target_binding_dict(" in guard_src, mod.__name__

    def test_the_source_producer_and_guard_share_one_fingerprint_helper(self):
        """Bug-8602: the same structural property, for the source side.

        ``capture_source_build_binding`` (optimizer/scheduler) and the
        query-router's re-derivation must both funnel through
        ``resolve_source_binding_dict``. If they forked, every aggregate
        carrying a recorded SOURCE binding would be refused and aggregate
        acceleration would collapse to source invisibly.
        """
        import inspect

        from shared import artifact_target_binding as atb

        assert "resolve_source_binding_dict(" in inspect.getsource(
            atb.capture_source_build_binding
        )
        assert "capture_source_build_binding(" in inspect.getsource(
            atb.current_source_build_binding
        ), (
            "the live source read no longer builds its binding through the "
            "capture helper, so the recorded and live fingerprints can diverge"
        )
        from src.routing import aggregate_generation_guard as agg_guard

        assert "source_build_binding_matches_live(" in inspect.getsource(
            agg_guard._source_binding_matches
        )

    def test_the_source_guard_is_actually_called_by_the_admission_gate(self):
        """A binding nobody reads is a write-only column. Pin the wiring: the
        admission gate must invoke the source re-proof, not merely define it."""
        import inspect

        from src.routing import aggregate_generation_guard as agg_guard

        src = inspect.getsource(agg_guard.assert_aggregate_route_admissible)
        assert "_source_binding_matches(db, row)" in src
        assert (
            AggregateDefinition.built_for_source_binding
            in agg_guard._ADMISSION_COLUMNS
        ), (
            "built_for_source_binding is not read by the admission query, so "
            "the guard would raise AttributeError or read a stale ORM value"
        )

    def test_both_guards_pass_the_same_session_arguments(self):
        """The helper falls back to a system session for persisted
        ``source_db.fallback_*`` values. The aggregate guard must not resolve
        with a different session set than the pocket guard, which has been in
        production since Bug-8473."""
        import inspect
        import re

        from src.routing import aggregate_generation_guard as agg_guard
        from src.routing import pocket_generation_guard as pkt_guard

        pattern = re.compile(r"resolve_target_binding_dict\((.*?)\)\n", re.S)

        def _kwargs(mod):
            src = inspect.getsource(mod._binding_matches)
            call = pattern.search(src)
            assert call, "could not read the call in " + mod.__name__
            return set(re.findall(r"(\w+)=", call.group(1)))

        assert _kwargs(agg_guard) == _kwargs(pkt_guard)


@pytest.fixture
async def binding_metadata_9138(tenant_schema_pool):
    """Tiny owned PostgreSQL surface for the real admission/catch transition."""
    import os
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from shared.db.models import Project, Model, ProjectConnection, DataTarget
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.security.credential_crypto import encrypt_json

    url = os.environ["TESSALLITE_VERSIONING_DB_URL"]
    async with tenant_schema_pool.schema(
        url, tables=[
            "aggregate_definitions", "pocket_definitions", "model_settings",
            "aggregate_refresh_policies", "aggregate_refresh_runs",
            "pocket_refresh_policies", "pocket_refresh_runs",
        ],
    ) as schema:
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        factory = async_sessionmaker(engine, expire_on_commit=False)
        project_id, model_id, connection_id, target_id, aggregate_id = [uuid.uuid4() for _ in range(5)]
        try:
            async with factory() as db:
                db.add(Project(id=project_id, slug="g15-binding", display_name="G15"))
                await db.flush()
                db.add(Model(id=model_id, project_id=project_id, slug="g15_binding", display_name="Binding", seed="g15"))
                db.add(ProjectConnection(id=connection_id, project_id=project_id, display_name="G15 target",
                    connection_type="postgresql", encrypted_credentials=encrypt_json({
                        "host": "localhost", "port": 5432, "database": "fixture", "user": "fixture",
                    }), config={}))
                await db.flush()
                await acquire_model_definition_lock(db, model_id)
                db.add(DataTarget(id=target_id, model_id=model_id, project_connection_id=connection_id,
                    target_type="postgresql", display_name="G15", config={"schema": "analytics"}))
                await db.flush()
                db.add(AggregateDefinition(id=aggregate_id, model_id=model_id, target_id=target_id,
                    physical_table_name="g15_binding", target_schema="analytics", grain=[],
                    status="fresh", is_stale=False, creation_reason="workload",
                    built_for_storage_binding={"target_id": str(target_id),
                        "project_connection_id": str(connection_id), "routing_fingerprint": "old-endpoint"}))
                db.add(PocketDefinition(
                    id=aggregate_id, model_id=model_id, target_id=target_id,
                    physical_table_name="g15_pocket", target_schema="analytics",
                    defining_sql="SELECT * FROM g15_binding", status="fresh",
                    query_fingerprint="g15-pocket", predicate_set_hash="g15-predicate",
                ))
                await db.commit()
            yield factory, model_id, project_id, aggregate_id
        finally:
            await engine.dispose()


async def _observed_binding_query_9138(db, model_id, project_id, aggregate_id, *, on_fallback=None):
    """Actual aggregate guard/catch; isolate only execution and unrelated audits."""
    from src.ir.logical_query import RouteDecision
    real_execute = routes_mod.execute_routed_query
    source_endpoint = types.SimpleNamespace(id="g15-source")

    async def execute(bound, decision, session):
        if decision.route_type == "aggregate":
            return await real_execute(bound, decision, session)
        if on_fallback:
            await on_fallback()
        return [{"answer": 42}], 24, ["answer"], source_endpoint

    aggregate = await db.get(AggregateDefinition, aggregate_id)
    decision = RouteDecision(route_type="aggregate", aggregate_id=aggregate_id,
        rewritten_query='SELECT 42 AS answer FROM "analytics"."g15_binding"',
        target_dialect="postgres", source_dialect="postgres",
        admitted_generation=aggregate_generation_of(aggregate), reason="G15 fixture")
    bound = types.SimpleNamespace(model=types.SimpleNamespace(
        id=model_id, project_id=project_id, slug="g15_binding", deployed_version_id=None))
    with patch('src.api.governed_query._refuse_unprovable_freshness'), \
         patch.object(qr_query_rewriter, "rewrite_for_source", AsyncMock(return_value="SELECT 42 AS answer")), \
         patch.object(qr_routed_execution, "execute_routed_query", execute):
        result = await routes_mod.execute_with_observation(bound=bound, decision=decision, db=db,
            user_identity="g15@fixture.invalid", tenant_id="g15", deferred=True)
    assert result[0] == [{"answer": 42}]
    assert result[2] == ["answer"]
    assert result[-1].route_type == "source"
    return result


def _assert_recovery_code(recovered, kind, code, reason_class):
    """The source decision names the recovery with its declared code, and the
    counted miss stores it in the route's own namespace (Bug-17260, Bug-17230)."""
    from shared.miss_reason_taxonomy import classify_reason

    if kind == "aggregate":
        assert recovered.aggregate_skipped_reasons == [code]
        assert recovered.pocket_skipped_reason is None
    else:
        assert recovered.pocket_skipped_reason == code
        assert not recovered.aggregate_skipped_reasons
    assert routes_mod.counted_miss_reason(recovered) == f"{kind}_skip:{code}"
    assert classify_reason(code) == reason_class


@pytest.mark.integration
async def test_permanent_binding_mismatch_demotes_only_observed_generation_9138(binding_metadata_9138):
    from shared.miss_reason_taxonomy import REPAIR

    factory, model_id, project_id, aggregate_id = binding_metadata_9138
    async with factory() as db:
        result = await _observed_binding_query_9138(db, model_id, project_id, aggregate_id)
        await db.commit()
    async with factory() as observer:
        assert (await observer.get(AggregateDefinition, aggregate_id)).status == "pending"
    _assert_recovery_code(result[-1], "aggregate", "storage_binding_mismatch", REPAIR)


@pytest.mark.integration
async def test_binding_demotion_cannot_clobber_replacement_9138(binding_metadata_9138):
    """A real second-session publication lands after observation, before UPDATE."""
    import asyncio
    from sqlalchemy import update
    factory, model_id, project_id, aggregate_id = binding_metadata_9138
    observed, published = asyncio.Event(), asyncio.Event()
    async with factory() as db:
        execute = db.execute

        async def before_demotion(statement, *args, **kwargs):
            if getattr(statement, "is_update", False) and statement.table.name == "aggregate_definitions":
                observed.set()
                await published.wait()
            return await execute(statement, *args, **kwargs)

        db.execute = before_demotion
        task = asyncio.create_task(_observed_binding_query_9138(db, model_id, project_id, aggregate_id))
        try:
            await asyncio.wait_for(observed.wait(), 3)
            async with factory() as replacement:
                await replacement.execute(update(AggregateDefinition).where(
                    AggregateDefinition.id == aggregate_id,
                ).values(physical_table_name="g15_replacement", built_for_storage_binding=None))
                await replacement.commit()
            published.set()
            result = await task
            await db.commit()
        finally:
            published.set()
            await asyncio.gather(task, return_exceptions=True)
    async with factory() as observer:
        current = await observer.get(AggregateDefinition, aggregate_id)
        assert current.status == "fresh"
        assert current.physical_table_name == "g15_replacement"
    # The replacement serves: a lost race is not repair or build evidence.
    from shared.miss_reason_taxonomy import INELIGIBLE

    _assert_recovery_code(result[-1], "aggregate", "artifact_generation_changed", INELIGIBLE)


@pytest.mark.integration
@pytest.mark.parametrize("unavailable", [False, True])
async def test_binding_resolution_uncertainty_is_not_permanent_mismatch_9138(binding_metadata_9138, unavailable):
    from sqlalchemy import update
    factory, model_id, project_id, aggregate_id = binding_metadata_9138
    # A well-formed source binding reaches the existing source identity owner.
    async with factory() as db:
        await db.execute(update(AggregateDefinition).where(AggregateDefinition.id == aggregate_id).values(
            built_for_storage_binding=None,
            built_for_source_binding={"model_id": str(model_id), "source_connection_id": str(uuid.uuid4()),
                "source_connection_project_id": str(project_id), "routing_fingerprint": "old-source"},
        ))
        await db.commit()
    current = AsyncMock(side_effect=RuntimeError("temporary metadata resolution outage")) if unavailable else AsyncMock(return_value=None)
    # The storage axis is not under test here: a missing storage binding is
    # itself a proved mismatch, so the storage proof is held true.
    with patch("shared.artifact_target_binding.current_source_build_binding", current), \
         patch("src.routing.aggregate_generation_guard._binding_matches", AsyncMock(return_value=True)):
        async with factory() as db:
            result = await _observed_binding_query_9138(db, model_id, project_id, aggregate_id)
            await db.commit()
    async with factory() as observer:
        assert (await observer.get(AggregateDefinition, aggregate_id)).status == ("fresh" if unavailable else "pending")
    from shared.miss_reason_taxonomy import INELIGIBLE, REPAIR

    _assert_recovery_code(
        result[-1], "aggregate",
        "artifact_generation_changed" if unavailable else "storage_binding_mismatch",
        INELIGIBLE if unavailable else REPAIR,
    )


@pytest.mark.asyncio
async def test_source_binding_proof_default_still_fails_closed_on_resolution_error_9138():
    """The opt-in classification preserves every existing finalisation caller."""
    from shared.artifact_target_binding import ArtifactSourceBuildBinding, source_build_binding_matches_live
    binding = ArtifactSourceBuildBinding(model_id="m", source_connection_id="c",
        source_connection_project_id="p", routing_fingerprint="fp")
    with patch("shared.artifact_target_binding.current_source_build_binding", AsyncMock(side_effect=RuntimeError("unavailable"))):
        assert await source_build_binding_matches_live(object(), binding) is False
        with pytest.raises(RuntimeError, match="unavailable"):
            await source_build_binding_matches_live(object(), binding, raise_on_resolution_error=True)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("kind", "artifact_cls", "demoted_status"),
    [("aggregate", AggregateDefinition, "pending"), ("pocket", PocketDefinition, "stale")],
)
@pytest.mark.parametrize("publish_replacement", [False, True])
async def test_missing_table_demotes_only_the_failed_generation(
    binding_metadata_9138, kind, artifact_cls, demoted_status, publish_replacement,
):
    from sqlalchemy import update
    from src.ir.logical_query import RouteDecision

    factory, model_id, project_id, artifact_id = binding_metadata_9138
    async with factory() as db:
        artifact = await db.get(artifact_cls, artifact_id)
        generation_of = aggregate_generation_of if kind == "aggregate" else pocket_generation_of
        decision = RouteDecision(
            route_type=kind, rewritten_query="SELECT 42", reason="Stored result",
            admitted_generation=generation_of(artifact), **{f"{kind}_id": artifact_id},
        )
        original_name = artifact.physical_table_name
        bound = types.SimpleNamespace(model=types.SimpleNamespace(
            id=model_id, project_id=project_id, slug="g15_binding",
        ))
        execute = db.execute

        async def replace_before_write(statement, *args, **kwargs):
            if publish_replacement and statement.is_update:
                async with factory() as writer:
                    await writer.execute(update(artifact_cls).where(
                        artifact_cls.id == artifact_id,
                    ).values(physical_table_name="g15_replacement"))
                    await writer.commit()
            return await execute(statement, *args, **kwargs)

        async def scan(_bound, route, _db):
            if route.route_type == kind:
                raise UndefinedTableError(f'relation "{original_name}" does not exist')
            return [{"answer": 42}], 0, ["answer"], types.SimpleNamespace(id="source")

        db.execute = replace_before_write
        with (
            patch.object(qr_query_rewriter, "rewrite_for_source", AsyncMock(return_value="SELECT 42")),
            patch.object(qr_routed_execution, "execute_routed_query", scan),
        ):
            result = await routes_mod.execute_with_observation(
                bound=bound, decision=decision, db=db, user_identity="g15@fixture.invalid",
                tenant_id="g15", deferred=True,
            )
        assert result[0] == [{"answer": 42}]
        assert result[-1].route_type == "source"
        await db.commit()
    async with factory() as observer:
        live = await observer.get(artifact_cls, artifact_id)
        assert live.status == ("fresh" if publish_replacement else demoted_status)
        assert live.physical_table_name == ("g15_replacement" if publish_replacement else original_name)
    from shared.miss_reason_taxonomy import INELIGIBLE, REPAIR

    # A missing table needs that artifact rebuilt; a replacement that landed
    # first serves, so the miss is neither repair nor build evidence.
    _assert_recovery_code(
        result[-1], kind,
        "artifact_generation_changed" if publish_replacement else "physical_identity_missing",
        INELIGIBLE if publish_replacement else REPAIR,
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    ("kind", "artifact_cls"),
    [("aggregate", AggregateDefinition), ("pocket", PocketDefinition)],
)
@pytest.mark.parametrize("read_phase", ["status", "result"])
async def test_bigquery_job_read_failure_keeps_the_admitted_artifact_fresh(
    binding_metadata_9138, kind, artifact_cls, read_phase,
):
    """Bug-17774 and Bug-13636: a failed job read leaves storage eligible."""
    from fastapi import HTTPException
    from google.api_core.exceptions import NotFound

    from shared.error_sanitizer import CLIENT_MESSAGES, SourceFault
    from shared.security.credential_crypto import encrypt_json
    from src.ir.logical_query import RouteDecision

    job = Mock(error_result=None)
    job.done.return_value = True
    if read_phase == "status":
        job.done.side_effect = NotFound("Not found: Job proj:query_job")
    else:
        # A missing results table is unrelated to the stored materialisation.
        message = "Not found: Table proj:temporary.query_results"
        job.result.side_effect = NotFound(
            message, errors=[{"reason": "notFound", "message": message}],
        )

    factory, model_id, project_id, artifact_id = binding_metadata_9138
    conn = types.SimpleNamespace(
        connection_type="bigquery",
        encrypted_credentials=encrypt_json({"service_account_json": "fixture"}),
        config={},
    )
    async with factory() as db:
        artifact = await db.get(artifact_cls, artifact_id)
        generation_of = aggregate_generation_of if kind == "aggregate" else pocket_generation_of
        generation = generation_of(artifact)
        decision = RouteDecision(
            route_type=kind, rewritten_query="SELECT 42", reason="Stored result",
            admitted_generation=generation, **{f"{kind}_id": artifact_id},
        )
        bound = types.SimpleNamespace(model=types.SimpleNamespace(
            id=model_id, project_id=project_id, slug="g15_binding",
        ))

        async def scan(query, route, session):
            assert route.route_type == kind
            return await qr_routed_execution._scan_materialization(query, route, conn, session, generation)

        with (
            patch("shared.source_executor._build_bq_client_and_job", return_value=(Mock(), job)),
            patch.object(qr_routed_execution, "execute_routed_query", scan),
            patch("src.api.query_failure_log._log_query_failure", new_callable=AsyncMock) as failure_log,
        ):
            with pytest.raises(HTTPException) as caught:
                await routes_mod.execute_with_observation(
                    bound=bound, decision=decision, db=db, user_identity="g15@fixture.invalid",
                    tenant_id="g15", deferred=True,
                )
        assert caught.value.status_code == 502
        assert caught.value.detail == CLIENT_MESSAGES[SourceFault.UNKNOWN]
        assert "execution_error" in failure_log.await_args.args
        await db.commit()
    async with factory() as observer:
        current = await observer.get(artifact_cls, artifact_id)
        assert generation_of(current) == generation
        assert current.status == "fresh"
        if kind == "pocket":
            assert current.failure_reason is None


@pytest.mark.integration
@pytest.mark.parametrize(
    ("kind", "artifact_cls", "run_cls", "refreshed_field"),
    [
        ("aggregate", AggregateDefinition, "AggregateRefreshRun", "last_refreshed_at"),
        ("pocket", PocketDefinition, "PocketRefreshRun", "last_refresh_at"),
    ],
)
async def test_answer_reports_the_refresh_of_the_generation_that_supplied_its_rows(
    binding_metadata_9138, kind, artifact_cls, run_cls, refreshed_field,
):
    """A refresh published after the post-scan generation check, before the
    answer's freshness is read, never relabels the rows: the 09:00 total is
    reported with 09:00 on the observed path and on a later cache hit, while
    the latest refresh attempt is still read live (Bug-18741, Bug-14412,
    Bug-13646, Bug-14413)."""
    from datetime import datetime, timezone

    from sqlalchemy import update

    import shared.db.models as db_models
    import src.api.query_observation as qr_observation
    import src.api.query_result_freshness as qr_freshness
    from src.api.query_contracts import ExecuteResponse
    from src.ir.logical_query import RouteDecision

    factory, model_id, project_id, artifact_id = binding_metadata_9138
    nine = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    ten = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
    owner = {f"{kind}_definition_id": artifact_id}

    async def publish_build(session, refreshed_at):
        run = getattr(db_models, run_cls)(refresh_mode="full", status="completed", **owner)
        session.add(run)
        await session.flush()
        await session.execute(update(artifact_cls).where(artifact_cls.id == artifact_id).values(
            active_refresh_run_id=run.id, **{refreshed_field: refreshed_at},
        ))
        await session.commit()

    async with factory() as db:
        await publish_build(db, nine)

    async def publish_ten_oclock_build():
        async with factory() as writer:
            await publish_build(writer, ten)

    real_freshness = qr_freshness._result_freshness

    async def freshness_after_a_newer_build(*args, **kwargs):
        await publish_ten_oclock_build()
        return await real_freshness(*args, **kwargs)

    conn = types.SimpleNamespace(connection_type="postgresql", config={})
    async with factory() as db:
        artifact = await db.get(artifact_cls, artifact_id)
        generation = (aggregate_generation_of if kind == "aggregate" else pocket_generation_of)(artifact)
        decision = RouteDecision(
            route_type=kind, rewritten_query="SELECT total", reason="Stored result",
            admitted_generation=generation, **{f"{kind}_id": artifact_id},
        )
        bound = types.SimpleNamespace(model=types.SimpleNamespace(
            id=model_id, project_id=project_id, slug="g15_binding",
        ))

        target = await db.get(db_models.DataTarget, artifact.target_id)

        async def scan(query, route, session):
            rows, scanned_bytes, columns = await qr_routed_execution._scan_materialization(
                query, route, conn, session, generation,
            )
            return rows, scanned_bytes, columns, target

        with (
            patch("src.execution.dispatcher.execute_on_connection",
                  AsyncMock(return_value=([{"total": 100}], 0, ["total"]))),
            patch.object(qr_routed_execution, "execute_routed_query", scan),
            patch.object(qr_freshness, "_result_freshness", freshness_after_a_newer_build),
        ):
            evidence = await qr_observation.execute_deferred_observation(
                bound=bound, decision=decision, db=db,
                user_identity="g15@fixture.invalid", tenant_id="g15",
            )
        await db.commit()

    assert evidence.decision.route_type == kind
    assert evidence.rows == ({"total": 100},)
    assert evidence.freshness.last_refreshed_at == nine
    assert evidence.freshness.latest_refresh_failed is False

    cached = ExecuteResponse(
        rows=[{"total": 100}], columns=["total"], route_type=kind, reason="Stored result",
        execution_ms=1, bytes_processed=0, rows_returned=1, freshness=evidence.freshness,
        aggregate_id=str(artifact_id) if kind == "aggregate" else None,
        pocket_id=str(artifact_id) if kind == "pocket" else None,
    )
    async with factory() as db:
        served = await qr_freshness._cached_response_with_current_freshness(
            cached, db, model_id=model_id,
        )
    assert served.rows == [{"total": 100}]
    assert served.freshness.last_refreshed_at == nine
