"""The fact groups a caller can use, without building its whole field list (Bug-11288).

Owner decision of 6 Nov 2026 (constitution 2.7). The gateway publishes one
catalogue per fact group a caller can use (Bug-11282); it needs only which
groups those are, not the caller's whole field list. A group is usable exactly
when the caller's field list (``field_surface_groups.batched_field_surface``)
lists it: when at least one of its measures binds for this caller. This answer
asks the same candidates through the same governed checks
(``field_surface_schedule``), in the same order, and stops for each group at
the first check that binds a measure. It never lists a group on metadata
alone, and it decides no visibility of its own.

The field list first tries one star check of the caller's whole model
(``field_surface.star_or_fields``); this answer takes the same choice. A model
without declared fact groups lists none; one whose groups are proved field by
field is answered group by group as above.
"""
from __future__ import annotations

from collections import OrderedDict
import logging
import time
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from shared.auth import project_access
from shared.auth.middleware import CurrentUser, enforce_model_scope, require_capability
from shared.config import settings as config_settings
from shared.db import session as db_session

logger = logging.getLogger(__name__)

router = APIRouter(tags=["query"])


class FactGroupIdentity(BaseModel):
    id: str
    name: str
    slug: str = ""  # the deployed slug a catalogue of this group is published under


class FactGroupAnswer(BaseModel):
    model_id: str
    deployed_version_id: str
    persona_id: Optional[str] = None
    # Exactly the groups the caller's field list lists, in its order (name, id).
    fact_groups: list[FactGroupIdentity] = Field(default_factory=list)


# Each replica keeps FIELD_SURFACE_CACHE_MAX_ENTRIES answers (LRU). No TTL:
# live field-surface keys include tenant, model deployment, principal, persona
# and policy. A change or restart forces a fresh governed answer on a miss.
_answer_cache: OrderedDict[tuple[str, ...], list[FactGroupIdentity]] = OrderedDict()


async def _binds_a_measure(fields: list[Any], probe: Callable[[list[Any]], Awaitable[Any | None]]) -> bool:
    """Whether the batches ``split_refused_batches`` keeps bind any measure.

    The same tree, walked in the same order, stopping at the first kept batch
    that binds one. A kept batch is not split further, as there.
    """
    if not fields:
        return False
    proved = await probe(fields)
    if proved is not None:
        return bool(proved.measures)
    if len(fields) == 1:
        return False
    middle = len(fields) // 2
    return await _binds_a_measure(fields[:middle], probe) or await _binds_a_measure(fields[middle:], probe)


async def usable_fact_groups(schedule: Any) -> list[dict[str, Any]]:
    """The declared groups of ``schedule`` that the full field list lists.

    Mirrors where ``batched_field_surface`` (no group chosen) adds measures to
    a group: its own ordinary measures, its measures shared with other groups,
    its time variants, and measures that bind only next to one of its
    dimensions. Dimension and filter proofs add no measure, so they are not
    asked. Each step asks what the full build asks; a refusal it needs later
    (the measures that bind only in context) is recorded the same way.
    """
    from shared.schemas.measure_kinds import is_time_variant
    from shared.semantic.sql_nodes import fragment
    from src.api.field_surface_groups import field_column, probe_sql
    from src.ir.logical_query import UnsupportedComposedQueryError
    from src.semantic.binder import _is_semantic_object_hidden

    model, shape = schedule.model, schedule.shape
    groups_of = schedule.measure_groups
    shared_alone: dict[str, bool] = {}  # measure of several groups -> refused alone for its group choice

    def check(group_id, render, *, raw=False, settleable=None):
        def refused(part):
            def note(exc):
                if len(part) == 1 and isinstance(exc.__cause__, UnsupportedComposedQueryError):
                    settleable.add(str(part[0].id))
            return None if settleable is None else note
        return lambda part: schedule.probe(render(part), group_id, raw=raw, refused=refused(part))

    def variant_sql(part):
        return probe_sql(model.slug, [field_column(field.name) for field in part])

    async def settled_alone(field) -> bool:
        # The full build proves a measure of several groups once, with no
        # group chosen; it is retried in context only after a group refusal.
        identity = str(field.id)
        if identity not in shared_alone:
            noted: set[str] = set()
            proved = await check(None, schedule.scalar_sql, settleable=noted)([field])
            shared_alone[identity] = proved is None and identity in noted
        return shared_alone[identity]

    async def usable(group_id, group_measures, group_dimensions) -> bool:
        ordinary = [field for field in group_measures if not is_time_variant(field)]
        variants = [field for field in group_measures if is_time_variant(field)]
        overlapping = [field for field in ordinary if len(groups_of[str(field.id)]) > 1]
        scalars = [field for field in ordinary if field not in overlapping]
        settleable: set[str] = set()
        if await _binds_a_measure(scalars, check(group_id, schedule.scalar_sql, settleable=settleable)):
            return True
        if await _binds_a_measure(overlapping, check(group_id, schedule.scalar_sql)):
            return True
        shared_variants = [field for field in variants if len(groups_of[str(field.id)]) > 1]
        unique_variants = [field for field in variants if field not in shared_variants]
        if await _binds_a_measure(unique_variants, check(None, variant_sql, raw=True)):
            return True
        if await _binds_a_measure(shared_variants, check(group_id, variant_sql, raw=True)):
            return True
        # No ordinary measure of this group bound alone, so each one is
        # retried next to a dimension exactly when the full build retries it.
        prefix = [field for field in scalars if str(field.id) in settleable]
        prefix += [field for field in overlapping if await settled_alone(field)]
        prefix = [field for field in ordinary if field in prefix]
        visible = [field for field in group_dimensions if schedule.include_hidden
                   or not _is_semantic_object_hidden(field, shape.hidden_column_ids)]
        if not prefix or not visible:
            return False
        shared = [field for field in prefix if len(groups_of[str(field.id)]) > 1]
        batches = [[field] for field in shared]
        if len(shared) < len(prefix):
            batches.append([field for field in prefix if field not in shared])
        for anchor in visible:
            def contextual_sql(fields, key=anchor.name):
                return probe_sql(
                    model.slug, [field_column(key), *(fragment(schedule.measure_sql(field)) for field in fields)],
                    group_by=key,
                )
            for batch in batches:
                if await _binds_a_measure(batch, check(None, contextual_sql)):
                    return True
        return False

    listed = []
    for group in shape.fact_groups:
        slot = schedule.slots.get(str(group["id"]))
        if slot is not None and await usable(str(group["id"]), *slot):
            listed.append(group)
    return listed


async def persona_fact_groups(db: Any, *, current_user: Any, model: Any, persona: Any | None) -> list[FactGroupIdentity]:
    """The fact groups the caller's field list lists, with far fewer checks.

    The caller has already authorized ``model`` and resolved ``persona``.
    """
    from src.api import field_compatibility as field_compat
    from src.api import field_surface as field_surface_mod
    from src.api.field_surface_build import FieldSurfaceBuild, current_build
    from src.api.field_surface_schedule import group_schedule
    from src.security import Principal, persona_gate

    principal = Principal.from_current_user(current_user)
    include_hidden = persona_gate.persona_includes_hidden(persona)
    key_inputs = dict(current_user=current_user, model=model, persona=persona, principal=principal,
                      include_hidden=include_hidden, fact_group_id=None, model_fact_groups=None)
    key, shape = await field_surface_mod._field_surface_key(db, **key_inputs)
    built = field_surface_mod._cached_field_surface(key)
    if built is not None:
        return [FactGroupIdentity(id=group.id, name=group.name, slug=group.slug)
                for group in (built.grouping.fact_groups if built.grouping else [])]
    if key in _answer_cache:
        _answer_cache.move_to_end(key)
        return [group.model_copy() for group in _answer_cache[key]]
    state = FieldSurfaceBuild(built=True)
    token = current_build.set(state)
    memo_token = field_compat.request_preparation_memo.set(field_compat.request_preparation_memo.get() or {})
    try:
        # The field list's own choice between one star and a check per field.
        # The star's hierarchies name no fact group, so they are not asked.
        star, unbindable = await field_surface_mod.star_or_fields(
            db, model=model, shape=shape, principal=principal, persona=persona,
            include_hidden=include_hidden, has_composites=field_surface_mod._has_composites(shape),
            include_hierarchy_surface=False,
        )
        groups = list(getattr(shape, "fact_groups", None) or [])
        if star is not None:
            # Only a model of one group has a grouping from its star.
            groups = groups if len(groups) == 1 and star.measures else []
        elif groups:
            schedule = await group_schedule(
                model=model, shape=shape, db=db, principal=principal, current_user=current_user,
                persona=persona, include_hidden=include_hidden, unbindable_field_ids=unbindable,
                fact_group_id=None, model_fact_groups=None,
            )
            groups = await usable_fact_groups(schedule)
    finally:
        field_compat.request_preparation_memo.reset(memo_token)
        current_build.reset(token)
        logger.info("Fact-group answer model=%s persona=%s checks=%d elapsed_ms=%.1f",
                    model.id, persona.id if persona else "-", state.checks,
                    (time.monotonic() - state.started) * 1000)
    answer = sorted((FactGroupIdentity(id=str(group["id"]), name=str(group["name"]),
                                       slug=str(group.get("slug") or "")) for group in groups),
                    key=lambda group: (group.name, group.id))
    # An input edited while the checks ran may have reached some of them.
    if (await field_surface_mod._field_surface_key(db, **key_inputs))[0] == key:
        _answer_cache[key] = [group.model_copy() for group in answer]
        _answer_cache.move_to_end(key)
        while len(_answer_cache) > config_settings.get_settings().FIELD_SURFACE_CACHE_MAX_ENTRIES:
            _answer_cache.popitem(last=False)
    return answer


@router.get("/models/{model_id}/fact-groups", response_model=FactGroupAnswer)
async def model_fact_groups(
    model_id: str,
    persona_id: str | None = None,
    expected_deployed_version_id: str | None = None,
    current_user: CurrentUser = Depends(require_capability("query")),
) -> FactGroupAnswer:
    """The fact groups of the deployed model this caller's field list lists.

    Authorized, deployed-version checked and persona-resolved exactly as
    ``GET .../field-surface``; a refusal there is the same refusal here.
    """
    from src.security.persona_gate import resolve_execution_persona

    enforce_model_scope(current_user, model_id)
    async for db in db_session.get_tenant_db(current_user.tenant_id):
        model = await project_access.load_authorized_model(
            db, current_user, model_id=model_id, min_role="viewer", service_scope_verified=True,
        )
        if model.deployed_version_id is None:
            raise HTTPException(status_code=409, detail="Model is not deployed")
        if expected_deployed_version_id is not None and str(model.deployed_version_id) != expected_deployed_version_id:
            raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
        persona = await resolve_execution_persona(
            db, current_user=current_user, model_id=model_id, requested_persona_id=persona_id,
        )
        groups = await persona_fact_groups(db, current_user=current_user, model=model, persona=persona)
        return FactGroupAnswer(
            model_id=str(model.id), deployed_version_id=str(model.deployed_version_id),
            persona_id=str(persona.id) if persona else None, fact_groups=groups,
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")
