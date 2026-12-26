"""Shared refresh pending-guard lifecycle helpers (Bug-7903 / DG99-CRITICAL-01).

The full and incremental refresh jobs replace an aggregate's physical target
table DURABLY (BigQuery CREATE OR REPLACE, cross-DB staging swap, same-DB
DROP+CTAS, incremental DELETE+INSERT) while the metadata transaction — the new
``active_refresh_run_id`` + manifest hash + VERIFIED evidence — is still
uncommitted. If the aggregate stays ``active`` across that window, a derived-grain
relabel/expression serve reads the NEW physical rows under the PRIOR run's proof
(wrong numbers). The fix is a UNIFORM pending-guard: snapshot the pre-refresh
status durably, flip ``active`` -> ``pending`` and COMMIT that flip BEFORE any
physical change, then restore to the durable prior status AFTER the new run +
manifest + evidence commit. ``pending`` is non-servable on every target (the
router binder loads ``status=="fresh"`` only; derived trust rule 5 +
build_serve_proof liveness gate reject a non-active artifact).

This module is the SINGLE home for that decision logic so the full and
incremental jobs cannot drift (Fable R1 #4). It performs no DDL; the caller owns
the physical build and the surrounding transaction/commit.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.artifact_version_gate import serving_pair
from shared.db.models import AggregateDefinition, AggregateRefreshRun
from shared.semantic.aggregate_build_messages import BUILD_MESSAGES
from shared.materialization.status import AWAITING_REVIEW

# Statuses a servable aggregate can hold before a refresh and be faithfully
# restored to afterwards. "fresh" serves; "disabled" is a user-owned
# non-serving state that a rebuild must PRESERVE (never silently re-activate).
_RESTORABLE_PRIOR = ("fresh", "disabled")

# An out-of-band disable or retirement owns its status and reason at completion.
_TERMINAL = ("disabled", "retired")


@dataclass
class PendingGuardDecision:
    """Outcome of :func:`enter_refresh_pending`.

    ``prior_status`` is the status the success path restores to. ``flipped`` is
    True when this run owns the pending window (a fresh flip OR a recovery of an
    already-non-servable aggregate whose durable snapshot is authoritative).
    ``needs_commit`` is True only when the caller must COMMIT the flip before the
    physical change (a fresh active->pending flip); a recovery needs no re-flip.
    """
    prior_status: str
    flipped: bool
    needs_commit: bool


class RefreshEntryChangedError(RuntimeError):
    """The aggregate's committed status moved after this refresh loaded it."""

    def __init__(self, aggregate_id: object, loaded: object, committed: object):
        self.aggregate_id = aggregate_id
        self.committed_status = committed
        state = (
            f"is {committed!r}" if loaded == committed
            else f"changed from {loaded!r} to {committed!r} before the refresh started"
        )
        super().__init__(f"aggregate {aggregate_id} {state}; nothing was rebuilt")


class AggregateApprovalRequiredError(ValueError):
    def __init__(self):
        super().__init__("Approve the AI recommendation before refreshing this aggregate.")


def require_aggregate_approval(status: str | None) -> None:
    if status == AWAITING_REVIEW:
        raise AggregateApprovalRequiredError()


async def confirm_refresh_entry_status(db: AsyncSession, agg_def: AggregateDefinition) -> None:
    """Row-lock the aggregate and prove the refresh may start (Bug-11682).

    Called before the pending-guard flip and before any aggregate DDL. The
    committed status must still be the status this refresh loaded and must not
    be ``retired``; otherwise the flip would write ``pending`` from stale state
    and the success restore would return a retired aggregate to service. The
    ``FOR UPDATE`` row lock is held until the caller's pending-guard commit, so
    no retirement can land between this check and the flip. Retirement claims
    also take the per-aggregate refresh lock (``claim_unchanged_retirement``),
    so they never overlap a running refresh at all.
    """
    result = await db.execute(
        select(AggregateDefinition.status)
        .where(AggregateDefinition.id == agg_def.id)
        .with_for_update()
    )
    committed = result.scalar_one_or_none()
    require_aggregate_approval(committed)
    if committed is None or committed == "retired" or committed != agg_def.status:
        raise RefreshEntryChangedError(agg_def.id, agg_def.status, committed)


def decide_refresh_pending(agg_def: AggregateDefinition) -> PendingGuardDecision:
    """Decide the pending-guard entry transition for one aggregate.

    A DURABLE recorded prior status (``refresh_prior_status``) ALWAYS wins — it
    survived a crash, an import-forced pending, or the early invalid->active
    self-heal — so a "disabled" aggregate rebuilt through any path is restored to
    DISABLED, never re-activated. Only a genuinely servable prior
    ("fresh"/"disabled") is honoured; anything else is a fresh refresh of a
    currently-servable aggregate (flip active) or a non-servable entry left
    untouched (invalid self-heal / out-of-band state).

    The caller applies the transition (sets ``status``/``refresh_prior_status``
    and commits when ``needs_commit``) — this function is pure.
    """
    recorded = getattr(agg_def, "refresh_prior_status", None)
    if recorded in _RESTORABLE_PRIOR:
        # Recovery: the durable snapshot is authoritative. A currently-active
        # aggregate (e.g. after the early self-heal cleared an invalid flag) still
        # needs the flip+commit so it is non-servable through the physical change;
        # an already non-servable one (pending/invalid) does not.
        return PendingGuardDecision(
            prior_status=recorded,
            flipped=True,
            needs_commit=(agg_def.status == "fresh"),
        )
    if agg_def.status == "fresh":
        return PendingGuardDecision(
            prior_status="fresh", flipped=True, needs_commit=True
        )
    # Not servable at entry and no durable snapshot: leave untouched; the legacy
    # invalid->active self-heal applies on success.
    return PendingGuardDecision(
        prior_status=agg_def.status, flipped=False, needs_commit=False
    )


async def restore_successful_refresh(
    db: AsyncSession,
    agg_def: AggregateDefinition,
    decision: PendingGuardDecision,
    *,
    storage_binding_matches: bool = True,
    source_binding_matches: bool = True,
) -> Optional[str]:
    """Stage the status and reason for a completed physical refresh.

    A disable or retirement committed during the build owns both status and
    reason. A durable modeller disable also survives recovery and a repoint.
    Other builds with moved bindings stay pending until a verified rebuild.
    """
    committed_status = await _read_committed_status(db, agg_def.id)
    if committed_status is None:
        return None
    if committed_status in _TERMINAL:
        agg_def.status = committed_status
    elif decision.flipped and decision.prior_status == "disabled":
        agg_def.status = "disabled"
        agg_def.invalid_reason = None
    elif not (storage_binding_matches and source_binding_matches):
        agg_def.status = "pending"
        agg_def.invalid_reason = BUILD_MESSAGES["refresh_connection_changed"]
    elif agg_def.status in ("pending", "invalid"):
        agg_def.status = "fresh"
        agg_def.invalid_reason = None
    else:
        return None
    agg_def.refresh_prior_status = None
    return agg_def.status


async def _withdraw_population_refused_generation(
    db: AsyncSession, agg_def: AggregateDefinition, reason: str,
) -> None:
    """Withdraw a population-refused generation without changing a disable."""
    committed_status = await _read_committed_status(db, agg_def.id)
    if committed_status is None or committed_status == "retired":
        raise RefreshEntryChangedError(agg_def.id, agg_def.status, committed_status)

    agg_def.is_stale = True
    if committed_status == "disabled":
        agg_def.status = committed_status
    elif getattr(agg_def, "refresh_prior_status", None) == "disabled":
        agg_def.status = "disabled"
        agg_def.invalid_reason = None
        agg_def.refresh_prior_status = None
    else:
        agg_def.status = "invalid"
        agg_def.invalid_reason = reason


def _latest_refresh_run(aggregate_id, *, generation_events_only: bool = False):
    """Select the latest refresh run of one aggregate.

    With ``generation_events_only`` a failed run that is not a population
    refusal is skipped: it built nothing, so it neither replaces the current
    generation nor resolves an earlier refusal. Completed and running runs
    still count, so a successful or in-flight rebuild keeps the generation.
    At equal start times a successful run wins over a failed one.
    """
    from sqlalchemy import or_

    from shared.semantic.aggregate_refresh_population import population_refusal_clause

    query = select(AggregateRefreshRun).where(
        AggregateRefreshRun.aggregate_definition_id == aggregate_id
    )
    if generation_events_only:
        query = query.where(or_(
            AggregateRefreshRun.status != AggregateRefreshRun.STATUS_FAILED,
            population_refusal_clause(AggregateRefreshRun.error_message),
        ))
    return query.order_by(
        AggregateRefreshRun.started_at.desc(),
        (AggregateRefreshRun.status == AggregateRefreshRun.STATUS_FAILED).asc(),
    ).limit(1)


async def _latest_population_refusal(
    db: AsyncSession, aggregate_id: object, *, generation_events_only: bool = False,
) -> AggregateRefreshRun | None:
    """Return the latest run when it is a failed population refusal, whatever
    deployment it was recorded under (see :func:`_latest_refresh_run`)."""
    from shared.semantic.aggregate_refresh_population import is_population_refusal

    runs = (await db.execute(
        _latest_refresh_run(aggregate_id, generation_events_only=generation_events_only)
        .execution_options(populate_existing=True)
    )).scalars().all()
    if not runs:
        return None
    latest = runs[0]
    if latest.status == AggregateRefreshRun.STATUS_FAILED and is_population_refusal(
        latest.error_message
    ):
        return latest
    return None


async def recorded_population_refresh_refusal(
    db: AsyncSession, aggregate_id: object, *,
    deployed_version_id: object, deploy_epoch: int | None,
) -> AggregateRefreshRun | None:
    """Return the latest failed run if it refused this deployed population.

    This decides whether another physical refresh can only repeat the refusal.
    Whether the refused generation may serve is decided separately, in
    :func:`reconcile_population_refresh_refusal`.
    """
    from shared.semantic.aggregate_refresh_population import population_refusal_recorded_for

    latest = await _latest_population_refusal(db, aggregate_id)
    if latest is not None and population_refusal_recorded_for(
        latest.error_message, deployed_version_id=deployed_version_id, deploy_epoch=deploy_epoch,
    ):
        return latest
    return None


def legacy_population_refusal_candidates():
    """Find possible withdrawals, including fresh builds with no stale flag."""
    from shared.semantic.aggregate_refresh_population import population_refusal_clause

    latest_error = (
        _latest_refresh_run(AggregateDefinition.id, generation_events_only=True)
        .with_only_columns(AggregateRefreshRun.error_message)
        .scalar_subquery()
    )
    return select(AggregateDefinition.id).where(
        AggregateDefinition.status.in_(("fresh", "pending")),
        population_refusal_clause(latest_error),
    )


async def reconcile_population_refresh_refusal(db: AsyncSession, aggregate_id: object) -> None:
    """Withdraw a generation whose population refusal no rebuild has superseded.

    A refusal recorded under the current deployment always withdraws it. A
    refusal recorded under an earlier deployment no longer suppresses a retry,
    but the refused generation stays unusable until a rebuild succeeds, so it
    is withdrawn while the router would refuse it (stale or built for another
    deployment). A later failed refresh for another reason built nothing and
    does not resolve the refusal; a later successful or running refresh
    supersedes it and keeps the generation. The refresh policy and the
    recorded runs are left as they are. The caller ends the transaction
    before scheduling physical work.
    """
    from shared.aggregate_refresh_lock import acquire_refresh_lock
    from shared.artifact_incremental_gate import artifact_refused_by_matcher
    from shared.db.models import Model
    from shared.semantic.aggregate_refresh_population import (
        population_refusal_reason,
        population_refusal_recorded_for,
    )

    if not await acquire_refresh_lock(db, aggregate_id):
        return
    row = (await db.execute(
        select(AggregateDefinition, Model.deployed_version_id, Model.deploy_epoch)
        .join(Model, Model.id == AggregateDefinition.model_id)
        .where(
            AggregateDefinition.id == aggregate_id,
            AggregateDefinition.status.in_(("fresh", "pending")),
        )
        .execution_options(populate_existing=True)
        .with_for_update(skip_locked=True)
    )).one_or_none()
    if row is None:
        return
    aggregate, version_id, epoch = row
    run = await _latest_population_refusal(db, aggregate_id, generation_events_only=True)
    if run is None:
        return
    refused_now = population_refusal_recorded_for(
        run.error_message, deployed_version_id=version_id, deploy_epoch=epoch,
    )
    if refused_now or artifact_refused_by_matcher(
        artifact_is_stale=bool(aggregate.is_stale),
        built_for_version_id=serving_pair(aggregate)[0],
        built_for_epoch=serving_pair(aggregate)[1],
        deployed_version_id=version_id,
        deploy_epoch=epoch,
    ):
        await _withdraw_population_refused_generation(
            db, aggregate, population_refusal_reason(run.error_message),
        )


async def persist_population_refresh_refusal(
    db: AsyncSession,
    agg_def: AggregateDefinition,
    *,
    reason: str,
    refresh_mode: str,
    triggered_by: str,
    deployed_version_id: object,
    deploy_epoch: int | None,
    run_id: object | None = None,
) -> tuple[AggregateRefreshRun, bool]:
    """Withdraw the generation and record the refusal in the same transaction.

    Both callers hold the aggregate refresh lock. A refusal from before the
    withdrawal rule may already have a run recorded under this deployment.
    Publish the new status while keeping that run and its original trigger.
    """
    from shared.semantic.aggregate_refresh_population import population_refusal_run_message

    reconciling = agg_def.status in ("fresh", "pending")
    await _withdraw_population_refused_generation(db, agg_def, reason)
    if reconciling:
        latest = await recorded_population_refresh_refusal(
            db, agg_def.id, deployed_version_id=deployed_version_id, deploy_epoch=deploy_epoch,
        )
        if latest is not None:
            await db.commit()
            return latest, False

    now = datetime.now(timezone.utc)
    run_kwargs = {"id": run_id} if run_id is not None else {}
    run = AggregateRefreshRun(
        **run_kwargs,
        aggregate_definition_id=agg_def.id,
        refresh_mode=refresh_mode,
        status=AggregateRefreshRun.STATUS_FAILED,
        triggered_by=triggered_by,
        started_at=now,
        completed_at=now,
        error_message=population_refusal_run_message(
            reason, deployed_version_id=deployed_version_id, deploy_epoch=deploy_epoch,
        ),
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return run, True


async def recover_session_after_refresh_failure(
    db: AsyncSession,
    *,
    run_id: object,
    agg_def_id: object,
) -> tuple[Optional[AggregateRefreshRun], Optional[AggregateDefinition]]:
    """Roll back an aborted refresh transaction, then re-load the run + aggregate
    rows by PRIMARY KEY so the failure-persistence writes run on a CLEAN session.

    Bug-8774 / Bug-9415 (F-009-06): when the exception that ends a refresh is a
    database DRIVER error (a deadlock, a lost connection, a constraint violation),
    the metadata session is left ABORTED. Every subsequent write in the except
    handler — the FAILED run status, ``is_stale``, the ``record_alert`` INSERT,
    the ``dispatch_alert`` SELECT and the terminal commit — is then silently lost
    or raises ``PendingRollbackError``: the run stays "running", ``is_stale`` is
    never set, no alert fires. The failure becomes INVISIBLE.

    Rolling back ends the aborted transaction so the failure state can be
    committed. A rollback, however, EXPIRES every ORM instance in the session, so
    reading ``run.id`` / ``agg_def.status`` afterwards would trigger a lazy
    attribute load that raises ``MissingGreenlet`` under async. Re-fetching by the
    caller's CACHED primary keys returns freshly-loaded instances the caller can
    write and commit without touching an expired attribute.

    The pending-guard's earlier ``status=="pending"`` flip and the "running" run
    row were both COMMITTED in a PRIOR transaction (``aggregate_refresh_guard``
    line ~887 / the Bug-8822 run-row commit), so this rollback never undoes them:
    the re-fetched aggregate carries the durable guard state and the failure branch
    applies the terminal non-servable status on top of it. Either row may be
    ``None`` if it was deleted mid-refresh (a model/aggregate delete that raced the
    build); the caller persists whatever survived and lets the delete stand.
    """
    await db.rollback()
    run = await db.get(AggregateRefreshRun, run_id) if run_id is not None else None
    agg_def = (
        await db.get(AggregateDefinition, agg_def_id)
        if agg_def_id is not None
        else None
    )
    return run, agg_def


async def _read_committed_status(db: AsyncSession, agg_id: object) -> Optional[str]:
    """Read the COMMITTED status of the aggregate row from the DB.

    A scalar SELECT of the column issues a fresh query (it does not return the
    session identity-map copy), so the scheduler's long-lived session sees a
    concurrent committed change rather than its own in-memory status. Keep
    the row locked through completion so a later writer cannot interleave
    between the decision and the update.
    Returns None if the row vanished (deleted mid-refresh) — the caller then
    leaves the status unchanged and lets the delete stand.
    """
    result = await db.execute(
        select(AggregateDefinition.status)
        .where(AggregateDefinition.id == agg_id)
        .with_for_update()
    )
    return result.scalar_one_or_none()
