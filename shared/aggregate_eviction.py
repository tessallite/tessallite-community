"""Shared aggregate eviction-policy logic.

Single source of truth for HOW a cap-enforcement sweep chooses which
active aggregate to retire first. Used by BOTH retirement entry points so
they can never drift apart again (F-009-07):

  - optimizer ``src/lifecycle/retirement.py``  — on-demand ``enforce_cap``
    called inside the create path;
  - scheduler ``src/jobs/retirement_sweep.py`` — the daily batch sweep.

The four policies mirror ``models.predictive_eviction_policy``:

  * ``predicted_first``    — unvalidated predictive aggregates die first.
  * ``validated_survives`` — predictive dies first unless the F10 feedback
                              sweep stamped ``predictive_validated_at``.
  * ``lru``                — least-*used* dies first regardless of origin.
                              Ranked by real query service (``hit_count``,
                              credited only when an aggregate actually serves
                              a query — F-004-07), NOT by refresh recency.
                              ``last_refreshed_at`` is only a tiebreaker among
                              aggregates with equal usage. (Bug-7062: ranking
                              by ``last_refreshed_at`` alone evicted hot
                              aggregates that were merely materialised long
                              ago while sparing idle ones refreshed recently.)
  * ``never_evict``        — cap enforcement is disabled; no aggregate is
                              retired (callers must short-circuit on this).

``eviction_sort_key`` returns a callable usable directly as ``list.sort``'s
``key=`` argument; the lowest tuple is evicted first.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Collection, Sequence
from shared.artifact_version_gate import serving_columns

#: The lifecycle event holding a build's predicted saving, in which a
#: replacement successor also names the predecessors (``replaces``) it must
#: serve for before they retire.
VALUE_PREDICTED = "value_predicted"

#: A retirement's measured daily saving, net of refresh time (constitution
#: 4.22), recorded in the retirement event by the retirer.
MEASURED_SAVING_KEY = "measured_saving_ms_per_day"


async def refresh_ms(db, windows: Sequence[tuple]) -> list[float]:
    """For each ``(aggregate_id, until)``, the time that the aggregate's
    completed refreshes started up to ``until`` took, its build included.
    One statement for any number of aggregates."""
    from sqlalchemy import select

    from shared.db.models import AggregateRefreshRun

    if not windows:
        return []
    runs = (await db.execute(select(
        AggregateRefreshRun.aggregate_definition_id,
        AggregateRefreshRun.started_at, AggregateRefreshRun.completed_at,
    ).where(
        AggregateRefreshRun.aggregate_definition_id.in_({aggregate_id for aggregate_id, _ in windows}),
        AggregateRefreshRun.status == "completed",
        AggregateRefreshRun.completed_at.is_not(None),
        AggregateRefreshRun.started_at <= max(until for _, until in windows),
    ))).all()
    by_aggregate: dict[Any, list] = {}
    for aggregate_id, started_at, completed_at in runs:
        by_aggregate.setdefault(aggregate_id, []).append((started_at, completed_at))
    return [
        sum((completed - started).total_seconds()
            for started, completed in by_aggregate.get(aggregate_id, ()) if started <= until) * 1000.0
        for aggregate_id, until in windows
    ]


async def retirement_saving(db, model_id, aggregate_id, *, now, window_days=None) -> dict:
    """The measured saving every automatic retirement records in its event
    (constitution 4.22), as ``{MEASURED_SAVING_KEY: ms per day or None}``.

    Over the ``window_days`` before ``now`` (the model's
    ``predictive.evaluation_window_days`` when not given), it is the measured
    figure aggregate ROI shows for the aggregate
    (``fingerprint_saving.display_savings_by_artifact`` with
    ``include_split_parts``): what every execution it answered, the parts of
    split statements included, saved against source runs of the same request
    in the window, less its share of the refresh time completed there, per
    day. Usage Analytics counts
    user requests only, so its figure can differ, in sign as well. An
    aggregate no query used saves nothing, so its figure is its refresh time,
    negative. ``None`` when it served queries none of which ran from the
    source in the window: nothing to compare with, so not measured.
    """
    from datetime import timedelta

    from shared.config.resolver import get_setting_model_or_system
    from shared.fingerprint_saving import display_savings_by_artifact

    if window_days is None:
        window_days = float(await get_setting_model_or_system(
            "predictive.evaluation_window_days", tenant_session=db, model_id=model_id,
        ))
    savings = (await display_savings_by_artifact(
        db, model_id, now - timedelta(days=window_days), now,
        ids=[aggregate_id], include_split_parts=True, include_retired=True,
    )).get(aggregate_id)
    if savings is None or (savings.measured is None and savings.accelerated_runs):
        return {MEASURED_SAVING_KEY: None}
    measured = savings.measured.amount if savings.measured is not None else 0.0
    return {MEASURED_SAVING_KEY: round(measured / window_days, 1)}

EVICTION_POLICIES: tuple[str, ...] = (
    "predicted_first",
    "lru",
    "validated_survives",
    "never_evict",
)

DEFAULT_EVICTION_POLICY = "predicted_first"


def eviction_sort_key(policy: str) -> Callable[[Any], tuple]:
    """Return a sort-key callable for the given eviction policy.

    The first tuple element is the kill-priority; the lowest tuple wins
    eviction. ``never_evict`` returns a constant-priority key so a caller
    that forgets to short-circuit still does no harm beyond an arbitrary
    stable order — but callers MUST short-circuit on ``never_evict`` to
    avoid retiring anything at all.
    """

    def key(agg: Any) -> tuple:
        is_predictive = agg.creation_reason == "predictive"
        # Recency proxy — last_refreshed_at falls back to created_at.
        last_seen = agg.last_refreshed_at or agg.created_at
        hit_rate = agg.estimated_hit_rate or 0.0
        # Bug-7062: real query-service count. Credited by the router only when
        # an aggregate actually serves a query (F-004-07), so it is the true
        # usage signal for LRU — unlike last_refreshed_at, which tracks
        # materialisation recency and is unrelated to whether anyone queries.
        hit_count = getattr(agg, "hit_count", 0) or 0

        if policy == "lru":
            # Least-USED dies first: ascending hit_count is the primary key so
            # a cold, never-served aggregate (hit_count=0) evicts before a hot
            # one, regardless of when either was last refreshed. last_seen only
            # breaks ties between aggregates with identical usage (older refresh
            # loses); predictive origin is the final tiebreaker.
            return (hit_count, last_seen, 0 if is_predictive else 1)
        if policy == "validated_survives":
            validated = is_predictive and (
                getattr(agg, "predictive_validated_at", None) is not None
            )
            return (
                0 if (is_predictive and not validated) else 1,
                hit_rate,
                last_seen,
            )
        # predicted_first (default) and never_evict both fall through here.
        # never_evict callers short-circuit before sorting.
        return (
            0 if is_predictive else 1,
            hit_rate,
            last_seen,
        )

    return key


def cap_countable_version_clause(
    *,
    version_column: Any,
    epoch_column: Any,
    deployed_version_id: Any,
    deploy_epoch: Any,
):
    """SQL arm restricting cap accounting to version-SERVABLE active aggregates.

    F-102-18 (Bug-9411): after a deploy/revert, an active aggregate whose
    ``built_for_version_id`` / ``built_for_epoch`` no longer match the model's
    deployed pointer is version-INCOMPATIBLE — the matcher's shared version gate
    (:mod:`shared.artifact_version_gate`) refuses to serve it. Yet it still counts
    as ``status == "fresh"``, so it occupied a ``max_aggregates`` slot and
    STARVED demand builds (11 dead rows of a 50 cap could not serve, and blocked
    new builds that could). Both cap-enforcement sites — the optimizer's on-demand
    ``enforce_cap`` and the scheduler's ``retirement_sweep`` — must count only the
    servable actives, and this ONE clause is the single source of truth so they
    cannot drift.

    On an UNDEPLOYED model (``deployed_version_id`` is None) every active is in
    its normal pre-deploy state and the historical all-active count is preserved
    (returns a tautology), so this never changes undeployed cap behaviour — it
    only frees the dead post-deploy slots. Uses ``not_(artifact_incompatible_sql)``
    so the two encodings of "compatible" stay identical to the runtime gate.
    """
    from sqlalchemy import not_, true

    from shared.artifact_version_gate import artifact_incompatible_sql

    if deployed_version_id is None:
        return true()
    return not_(
        artifact_incompatible_sql(
            version_column,
            epoch_column,
            deployed_version_id,
            deploy_epoch,
        )
    )


# ---------------------------------------------------------------------------
# Cap admission (branch audit BA-05)
# ---------------------------------------------------------------------------
#
# Protected aggregates are outside the cap entirely: they are never counted
# against ``max_aggregates`` and never retired to make room. The cap bounds the
# version-servable, active, UNPROTECTED aggregates only. Every creator and the
# periodic sweep apply this one counting rule, so an aggregate admitted by a
# creator is never contradicted by the next sweep.
#
# Admitting one more unprotected aggregate has three outcomes:
#
#   * AVAILABLE — the unprotected count is below the cap; nothing is retired.
#   * EVICTION  — the lowest-value unprotected aggregates (by the model's
#                 eviction policy) retire to make room. Only unprotected
#                 aggregates are counted; room can be made unless refresh-held
#                 aggregates hold it (below).
#   * EXEMPT    — the ``never_evict`` policy disables cap enforcement.
#
# A protected aggregate being created needs no room and is admitted without
# retiring anything.
#
# Bug-11480: an aggregate a refresh holds non-servable (``pending``/``invalid``)
# whose durable ``refresh_prior_status`` is ``fresh`` returns to ``fresh`` when
# the refresh settles, with no cap check. Admission therefore counts it as
# occupying its slot, but never retires it: retiring a row mid-refresh would
# race the refresh's physical writes. When room can only be made by retiring
# such rows, admission is refused (``CapAdmissionBusyError``); the caller
# retries once the refresh has settled.
#
# Bug-11677: a refresh-held row whose latest refresh run ended ``failed`` and
# has no run in progress is not being refreshed: nothing will settle and free
# the slot. It still occupies its slot (the scheduler sweep may rebuild it to
# ``fresh``), but no refresh's physical writes are in flight, so admission may
# retire it. Such rows are retired before any serving aggregate, because they
# serve nothing.


class CapAdmissionBusyError(ValueError):
    """Cap room is held by aggregates a refresh will restore to fresh."""


class CapAdmissionChangedError(ValueError):
    """A lost victim claim left the cap full; the caller retries creation."""


class CapAdmission(str, Enum):
    AVAILABLE = "available"
    EVICTION = "eviction"
    EXEMPT = "exempt"


@dataclass(frozen=True)
class CapAdmissionPlan:
    outcome: CapAdmission
    policy: str
    cap: int
    counted: int
    victims: list[Any] = field(default_factory=list)


def normalise_eviction_policy(policy: Any) -> str:
    return policy if policy in EVICTION_POLICIES else DEFAULT_EVICTION_POLICY


def _is_protected(agg: Any) -> bool:
    return bool(getattr(agg, "protected", False))


def _counted(actives: list[Any]) -> list[Any]:
    """The aggregates that occupy cap slots: unprotected ones only."""
    return [a for a in actives if not _is_protected(a)]


def plan_cap_admission(
    *,
    policy: Any,
    cap: int,
    actives: list[Any],
    refreshing: Sequence[Any] = (),
    failed: Sequence[Any] = (),
    held: Collection[Any] = (),
) -> CapAdmissionPlan:
    """Decide how one more unprotected aggregate is admitted under the cap.

    ``actives`` are the version-servable ``status='fresh'`` aggregates;
    ``refreshing`` are the aggregates a refresh will restore to ``fresh``
    (Bug-11480); ``failed`` are refresh-held aggregates whose last refresh
    failed with none in progress (Bug-11677). All occupy slots; ``refreshing``
    ones are never retired, and ``failed`` ones retire before ``actives``.
    ``held`` are the ids of replacement predecessors whose retirement waits
    until their successor is built: they occupy their slots and are never
    chosen as victims. Protected ones are ignored. Raises
    ``CapAdmissionBusyError`` when room cannot be made from the rest of
    ``failed`` and ``actives``.
    """
    policy = normalise_eviction_policy(policy)
    key = eviction_sort_key(policy)
    held_ids = {str(identity) for identity in held}

    def evictable(rows: Sequence[Any]) -> list[Any]:
        return [a for a in _counted(list(rows)) if not held_ids or str(a.id) not in held_ids]

    counted = _counted(list(failed)) + _counted(actives)
    retirable = sorted(evictable(failed), key=key) + sorted(evictable(actives), key=key)
    occupied = len(counted) + len(_counted(list(refreshing)))
    base = dict(policy=policy, cap=cap, counted=occupied)
    if policy == "never_evict":
        return CapAdmissionPlan(CapAdmission.EXEMPT, **base)
    if occupied < cap:
        return CapAdmissionPlan(CapAdmission.AVAILABLE, **base)
    needed = occupied - cap + 1
    if needed > len(retirable):
        if len(retirable) < len(counted):
            raise CapAdmissionBusyError(
                "Aggregate capacity is held by aggregates a replacement keeps "
                "until its successor is built, or by aggregates being refreshed; "
                "retry once the replacement completes."
            )
        raise CapAdmissionBusyError(
            "Aggregate capacity is held by aggregates being refreshed; "
            "retry after the refresh completes."
        )
    return CapAdmissionPlan(CapAdmission.EVICTION, victims=retirable[:needed], **base)


def plan_cap_sweep(
    *, policy: Any, cap: int, actives: list[Any], held: Collection[Any] = (),
) -> list[Any]:
    """Victims for a periodic sweep: bring the unprotected count down to the cap.

    ``held`` replacement predecessors count but are never victims; when only
    they remain over the cap, the replacement retires them once it completes.
    """
    policy = normalise_eviction_policy(policy)
    counted = _counted(actives)
    if policy == "never_evict" or len(counted) <= cap:
        return []
    held_ids = {str(identity) for identity in held}
    evictable = [a for a in counted if str(a.id) not in held_ids]
    return sorted(evictable, key=eviction_sort_key(policy))[: len(counted) - cap]


async def plan_model_cap_admission(
    db: Any, model: Any, *, held: Collection[Any] = (),
) -> CapAdmissionPlan:
    """Admission decision for one more unprotected aggregate on ``model``.

    ``held`` names aggregates that may not be chosen as victims (see
    ``plan_cap_admission``), such as the predecessors of the replacement
    being admitted. The predecessors of a successor that is not ready to answer
    are held as well, whoever asks for room (``replacement_predecessors``).
    ``never_evict`` disables cap enforcement, so no rows are read for it.
    """
    policy = normalise_eviction_policy(
        getattr(model, "predictive_eviction_policy", DEFAULT_EVICTION_POLICY)
    )
    if policy == "never_evict":
        return plan_cap_admission(policy=policy, cap=model.max_aggregates, actives=[])
    rows = await _load_cap_admission_rows(db, model)
    held_rows = [r for r in rows if r.status != "fresh"]
    failed_ids = await _ids_with_failed_latest_run(db, [r.id for r in held_rows])

    def plan(held_ids: Collection[Any]) -> CapAdmissionPlan:
        return plan_cap_admission(
            policy=policy,
            cap=model.max_aggregates,
            actives=[r for r in rows if r.status == "fresh"],
            refreshing=[r for r in held_rows if r.id not in failed_ids],
            failed=[r for r in held_rows if r.id in failed_ids],
            held=held_ids,
        )

    admission = plan(held)
    if admission.outcome is not CapAdmission.EVICTION:
        return admission
    # Only an eviction can touch a predecessor, so only then is it read.
    gated = await replacement_predecessors(db, model)
    return plan({str(identity) for identity in held} | gated) if gated else admission


async def replacement_predecessors(db: Any, model: Any) -> set[str]:
    """Aggregates that serve until the successor replacing them is built.

    A successor's ``value_predicted`` lifecycle event names them in
    ``replaces``. The hold ends when the successor can serve the deployed
    version (the next optimizer sweep retires them) or is retired. A manual or
    protected aggregate takes no part in automatic replacement, so an intent
    that names one holds nothing for it.
    """
    from uuid import UUID

    from sqlalchemy import select

    from shared.aggregate_replacement import (
        automatic_replacement_allowed, replacement_predecessor_ids, serves_deployed_version,
    )
    from shared.db.models import AggregateDefinition, AggregateLifecycleEvent as Event

    successors = (await db.execute(
        select(AggregateDefinition.__table__, Event.payload["replaces"].label("replaces"))
        .join(Event, AggregateDefinition.id == Event.aggregate_id)
        .where(
            Event.model_id == model.id,
            Event.event_type == VALUE_PREDICTED,
            Event.payload.has_key("replaces"),
            AggregateDefinition.status != "retired",
        )
    )).all()
    named = {
        predecessor
        for successor in successors
        if automatic_replacement_allowed(successor) and not serves_deployed_version(
            successor, model.id, model.deployed_version_id, model.deploy_epoch,
        )
        for predecessor in replacement_predecessor_ids({"replaces": successor.replaces}, successor.id)
    }
    if not named:
        return set()
    originals = (await db.execute(
        select(
            AggregateDefinition.id, AggregateDefinition.creation_reason, AggregateDefinition.protected,
        ).where(AggregateDefinition.id.in_([UUID(predecessor) for predecessor in named]))
    )).all()
    return {str(original.id) for original in originals if automatic_replacement_allowed(original)}


async def _ids_with_failed_latest_run(db: Any, aggregate_ids: list[Any]) -> set[Any]:
    """The aggregates whose most recent refresh run ended ``failed``.

    Bug-11677: a run in progress is the latest run, so a row listed here has
    no refresh running. A row with no run at all (an import-forced ``pending``
    awaiting its first rebuild) is not listed: its refresh has not happened.
    """
    if not aggregate_ids:
        return set()
    from sqlalchemy import func, select

    from shared.db.models import AggregateRefreshRun as Run

    latest = (
        select(Run.aggregate_definition_id, func.max(Run.started_at).label("started_at"))
        .where(Run.aggregate_definition_id.in_(aggregate_ids))
        .group_by(Run.aggregate_definition_id)
        .subquery()
    )
    result = await db.execute(
        select(Run.aggregate_definition_id, Run.status).join(
            latest,
            (Run.aggregate_definition_id == latest.c.aggregate_definition_id)
            & (Run.started_at == latest.c.started_at),
        )
    )
    statuses: dict[Any, set[str]] = {}
    for agg_id, status in result.all():
        statuses.setdefault(agg_id, set()).add(status)
    # Two runs sharing the latest start time: any running one wins.
    return {
        agg_id for agg_id, seen in statuses.items()
        if seen == {Run.STATUS_FAILED}
    }


async def _load_cap_admission_rows(db: Any, model: Any) -> list[Any]:
    """The rows that occupy cap slots for admission, in one query.

    The version-servable fresh aggregates (as ``load_cap_countable_actives``)
    plus the refresh-held rows a refresh will restore to fresh (Bug-11480).
    The latter are counted whatever version they were last built for: the
    refresh rebuilds them for the deployed version.
    """
    from sqlalchemy import and_, or_, select

    from shared.db.models import AggregateDefinition

    servable = cap_countable_version_clause(
        version_column=serving_columns(AggregateDefinition)[0],
        epoch_column=serving_columns(AggregateDefinition)[1],
        deployed_version_id=getattr(model, "deployed_version_id", None),
        deploy_epoch=getattr(model, "deploy_epoch", None),
    )
    result = await db.execute(
        select(AggregateDefinition).where(
            AggregateDefinition.model_id == model.id,
            or_(
                and_(AggregateDefinition.status == "fresh", servable),
                and_(
                    AggregateDefinition.status.in_(("pending", "invalid")),
                    AggregateDefinition.refresh_prior_status == "fresh",
                ),
            ),
        )
    )
    return list(result.scalars().all())


async def load_cap_countable_actives(db: Any, model: Any) -> list[Any]:
    """The version-servable active aggregates for ``model``.

    One query shared by the model-service create path, the optimizer creator
    and the scheduler sweep; the planners above drop protected rows.
    """
    from sqlalchemy import select

    from shared.db.models import AggregateDefinition

    servable = cap_countable_version_clause(
        version_column=serving_columns(AggregateDefinition)[0],
        epoch_column=serving_columns(AggregateDefinition)[1],
        deployed_version_id=getattr(model, "deployed_version_id", None),
        deploy_epoch=getattr(model, "deploy_epoch", None),
    )
    result = await db.execute(
        select(AggregateDefinition).where(
            AggregateDefinition.model_id == model.id,
            AggregateDefinition.status == "fresh",
            servable,
        )
    )
    return list(result.scalars().all())


async def claim_unchanged_retirement(db: Any, aggregate: Any, retired_at: Any) -> bool:
    """Retire only the generation and usage evidence selected by this sweep.

    The conditional UPDATE locks the row until the owning caller commits. A
    concurrent refresh or hit cannot be overwritten by an older candidate list.
    Selection remains unlocked, including creator pre-admission planning.

    Bug-11682: the claim takes the per-aggregate refresh lock (the key every
    refresh holds from before it loads the row), held until the caller
    commits. A refresh in flight refuses the claim; a refresh starting later
    waits out the claim and then reads ``retired``.
    """
    # Run rows are history, not lock ownership: a crashed worker may leave an
    # older run "running" even after a successful recovery. The shared lock
    # excludes a genuinely active refresh; generation comparisons below exclude
    # one that completed since selection (Bug-11834).
    from sqlalchemy import update
    from shared.aggregate_refresh_lock import acquire_refresh_lock
    from shared.db.models import AggregateDefinition

    if not await acquire_refresh_lock(db, aggregate.id):
        return False

    # A modeller can take ownership of an already-disabled aggregate by
    # clearing its system reason while the status remains disabled.
    fields = ("status", "invalid_reason", "active_refresh_run_id", "last_refreshed_at", "hit_count",
              "predictive_validated_at", "estimated_hit_rate", "protected", "creation_reason")
    if aggregate.status == "invalid":
        # A different failure can supersede a population refusal without a status change.
        fields += ("is_stale", "refresh_prior_status")
    result = await db.execute(update(AggregateDefinition).where(
        AggregateDefinition.id == aggregate.id,
        *(getattr(AggregateDefinition, key).is_not_distinct_from(getattr(aggregate, key)) for key in fields),
    ).values(status="retired", retired_at=retired_at).execution_options(synchronize_session="fetch"))
    return result.rowcount == 1


async def claim_cap_admission_victims(
    db: Any, model: Any, plan: CapAdmissionPlan, retired_at: Any,
    *, held: Collection[Any] = (),
) -> list[Any]:
    """Retire the admission plan's victims that are unchanged since planning.

    Shared by every create path (model-service API, optimizer creator). Each
    victim is claimed with ``claim_unchanged_retirement``; a claimed victim is
    marked ``retired`` in the ORM as well. Bug-7910: a lost claim (a concurrent
    refresh or hit) never admits over the cap, so the cap is planned again and
    creation is refused while it still needs an eviction. Raises
    ``CapAdmissionChangedError`` or, from the replan, ``CapAdmissionBusyError``.
    """
    claimed: list[Any] = []
    for agg in plan.victims:
        if not await claim_unchanged_retirement(db, agg, retired_at):
            continue
        agg.status = "retired"
        agg.retired_at = retired_at
        claimed.append(agg)
    if len(claimed) != len(plan.victims):
        remaining = await plan_model_cap_admission(db, model, held=held)
        if remaining.outcome is CapAdmission.EVICTION:
            raise CapAdmissionChangedError(
                "Aggregate capacity changed during creation; retry the build."
            )
    return claimed
