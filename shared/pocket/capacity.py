"""Serialize pocket admission and protect manual ownership during replacement."""
from __future__ import annotations

from datetime import datetime, timezone
from contextlib import AsyncExitStack

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from shared.artifact_version_gate import serving_pair
from shared.config.resolver import get_setting_model_or_system
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import Model, PocketDefinition
from shared.artifact_version_gate import artifact_built_for_current
from shared.pocket.containment import predicate_set_contains
from shared.pocket.predicate_data import population_predicates


class PocketCapacityError(ValueError):
    pass


async def reserve_pocket_capacity(db, model_id, replacement_ids=()):
    # This transaction ends when the new definition is committed, before the
    # source build. The unmaterialized definition reserves its slot durably.
    await acquire_model_definition_lock(db, model_id)
    maximum = int(await get_setting_model_or_system(
        "pocket.max_per_model", tenant_session=db, model_id=model_id,
    ))
    result = await db.execute(select(PocketDefinition).where(
        PocketDefinition.model_id == model_id, PocketDefinition.retired_at.is_(None),
    ).execution_options(populate_existing=True))
    active = list(result.scalars().all())
    requested = {str(identity) for identity in replacement_ids}
    replaceable = [p for p in active if str(p.id) in requested and p.creation_origin == "auto"
                   and p.status != "invalidating"]
    if len(replaceable) != len(requested):
        raise PocketCapacityError("A replacement pocket changed or is manually protected; refresh the plan.")
    if len(active) + 1 - len(replaceable) > maximum:
        raise PocketCapacityError("The model pocket limit is reached; no reserved replacement slot is available.")
    return replaceable


async def complete_pocket_replacement(db, new_pocket, replacement_ids, *, demand=(), covers_predecessors=False):
    """Retire the predecessors once the new pocket can take their place.

    The new pocket's built population (its predicates plus the creator
    population its refresh recorded) must hold every ``demand`` slice it was
    credited with and, when the predecessors retire because it covers them
    (``covers_predecessors``), every row each predecessor holds. Freshness
    alone does not show that two populations are interchangeable.
    """
    if not replacement_ids:
        return
    from shared.pocket_refresh_lock import PocketRefreshInFlightError, pocket_refresh_lock

    async with AsyncExitStack() as locks:
        refresh_conflict = False
        try:
            for identity in sorted(replacement_ids, key=str):
                await locks.enter_async_context(pocket_refresh_lock(db, identity))
        except PocketRefreshInFlightError:
            refresh_conflict = True
        await _complete_replacement(
            db, new_pocket, replacement_ids, refresh_conflict,
            demand=demand, covers_predecessors=covers_predecessors,
        )


async def _complete_replacement(
    db, new_pocket, replacement_ids, refresh_conflict, *, demand=(), covers_predecessors=False,
):
    from shared.physical_cleanup import schedule_model_physical_cleanup, attempt_scheduled_physical_cleanup

    await acquire_model_definition_lock(db, new_pocket.model_id)
    await db.refresh(new_pocket)
    await db.refresh(new_pocket, attribute_names=["predicates"])
    model = await db.get(Model, new_pocket.model_id, populate_existing=True)
    usable = (
        new_pocket.status == "fresh" and new_pocket.retired_at is None
        and new_pocket.row_manifest and new_pocket.active_refresh_run_id
        and str(new_pocket.row_manifest.get("build_refresh_run_id")) == str(new_pocket.active_refresh_run_id)
        and model is not None
        and (model.deployed_version_id is None or artifact_built_for_current(
            *serving_pair(new_pocket),
            model.deployed_version_id, model.deploy_epoch))
    )
    result = await db.execute(select(PocketDefinition).where(
        PocketDefinition.model_id == new_pocket.model_id,
        PocketDefinition.id.in_(replacement_ids), PocketDefinition.retired_at.is_(None),
    ).options(selectinload(PocketDefinition.predicates)).execution_options(populate_existing=True))
    victims = list(result.scalars().all())
    built = population_predicates(new_pocket)
    delivers = built is not None and all(
        predicate_set_contains(built, list(slice_)) for slice_ in demand
    ) and (
        not covers_predecessors or all(
            (held := population_predicates(p)) is None or predicate_set_contains(built, held)
            for p in victims
        )
    )
    protected = not usable or not delivers or refresh_conflict or len(victims) != len(replacement_ids) or any(
        p.creation_origin != "auto" or p.status == "invalidating" for p in victims
    )
    if protected:
        # Never take away a manual edit made while the replacement was built.
        retiring = [new_pocket]
        new_pocket.failure_reason = (
            "Replacement cancelled: the new pocket is unusable, does not hold the population "
            "it was planned to cover, or a predecessor changed."
        )
    else:
        retiring = victims
    await schedule_model_physical_cleanup(
        db, model_id=new_pocket.model_id, aggregate_definitions=[],
        pocket_definitions=retiring, requested_by="optimizer:pocket-replacement",
    )
    now = datetime.now(timezone.utc)
    for pocket in retiring:
        pocket.retired_at = now
    await db.commit()
    await attempt_scheduled_physical_cleanup(db)
    if protected:
        raise PocketCapacityError("Replacement cancelled; predecessors remain available.")
