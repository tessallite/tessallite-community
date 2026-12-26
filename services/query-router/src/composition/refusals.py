"""The fixed refusal for measures asked by dimensions they do not go with.

The offending pairs are read from the caller's own field list: the fact groups
the router proved for this caller, each with its measures and dimensions. A
pair is offending when no fact group of that list holds both. Nothing is bound
again here, and a field outside the caller's list is never named: the refusal
the router already raised then stands as it is.
"""
from __future__ import annotations


import uuid

from fastapi import HTTPException

from src.ir.logical_query import (
    MeasureDimensionsUnavailableError,
    SemanticBindingError,
    TextKeyComparisonUnavailableError,
)

_REFUSALS_COVERED = {"composed_query_unsupported", "field_compatibility"}
_UNDEFINED_COLUMN = "42703"  # a conformed name asked for a fact group that does not bind it


async def as_measures_not_available(exc, body, logical_query, db, *, persona, current_user):
    """Return the fixed refusal for ``exc`` when its cause is an offending pair."""
    import src.api.field_surface as _owner_api_field_surface
    import src.api.query_failure_log as _owner_api_query_failure_log
    from shared.db.models import Model

    from src.api.field_surface_build import current_build

    detail = exc.detail
    if isinstance(exc.__cause__, TextKeyComparisonUnavailableError):
        return exc
    # A refusal of the bind or of the combination, by its type. The pairs are
    # then judged from the caller's field list alone, so the fixed sentence is
    # given only when an asked pair really does not go together.
    covered = isinstance(exc.__cause__, SemanticBindingError) or (isinstance(detail, dict) and (
        detail.get("error_type") in _REFUSALS_COVERED or detail.get("sqlstate") == _UNDEFINED_COLUMN))
    if exc.status_code != 422 or not covered or current_user is None:
        return exc
    if current_build.get() is not None:
        return exc  # a field-list build asks its own questions; do not build inside it
    try:
        # The request has already passed the model's access check.
        model = await db.get(Model, uuid.UUID(str(body.model_id)))
        surface, _ = await _owner_api_field_surface.persona_field_surface(
            db, current_user=current_user, model=model, persona=persona,
            # The field-list owner takes the choices as "model:persona" items.
            model_persona=[f"{model_id}:{persona_id}"
                           for model_id, persona_id in (body.model_personas or {}).items()],
            fact_group_id=body.fact_group_id, model_fact_groups=body.model_fact_groups,
        )
        from src.semantic.snapshot_resolver import resolve_deployed_shape

        shape = await resolve_deployed_shape(model, db)
        operands = await _composite_operand_groups(db, model, shape, set(surface.measures))
    except Exception:  # noqa: BLE001 - the original refusal is the answer when the list cannot be read
        _owner_api_query_failure_log.logger.debug("Field list unavailable for a refusal of model %s", body.model_id, exc_info=True)
        return exc
    pairs = offending_pairs(surface, logical_query, operands, shape)
    if not pairs:
        return exc
    error = MeasureDimensionsUnavailableError(pairs, model.display_name or model.slug)
    return HTTPException(status_code=422, detail={
        "message": str(error), "error_type": error.error_type,
        "offending_pairs": [{"measure_name": m, "dimension_name": d} for m, d in error.pairs],
    })


def _listed_levels(surface, shape):
    """Levels of the hierarchies in the caller's list, by the name a query asks them with."""
    listed = {str(identity) for identity in (getattr(surface, "hierarchies", None) or [])}
    return {
        f"{hierarchy['name']}.{level['name']}".casefold(): (f"{hierarchy['name']}.{level['name']}", level)
        for hierarchy in (getattr(shape, "hierarchy_rows", None) or []) if str(hierarchy["id"]) in listed
        for level in hierarchy.get("levels", [])
    }


def offending_pairs(surface, logical_query, composite_operands=None, shape=None):
    """Pairs of asked measure and dimension that no fact group of the list holds."""
    grouping = surface.grouping
    if grouping is None or not grouping.fact_groups:
        return []
    listed_measures = {name.casefold(): name for name in surface.measure_names}
    listed_dimensions = {name.casefold(): name for name in surface.dimension_names}
    conformed = {item.name.casefold(): item for item in grouping.conformed_dimensions}
    levels = _listed_levels(surface, shape)
    measures = [str(name) for name in (logical_query.requested_measures or []) if name != "__row_count"]
    dimensions = list(dict.fromkeys(
        [str(name) for name in (logical_query.requested_dimensions or [])]
        + [str(item.dimension_name) for item in (logical_query.filters or [])]))
    if not measures or not dimensions:
        return []
    if any((composite_operands or {}).get(name.casefold(), ()) is None for name in measures):
        return []  # a composite whose parts are in another model: nothing is proven here
    if any(name.casefold() not in listed_measures for name in measures) or any(
            name.casefold() not in listed_dimensions and name.casefold() not in conformed
            and name.casefold() not in levels
            for name in dimensions):
        return []  # a field outside the caller's list: the ordinary answer stands
    held = {group.id: ({field.name.casefold() for field in group.measures},
                       {field.name.casefold() for field in group.dimensions})
            for group in grouping.fact_groups}

    def group_holds(group_id, dimension):
        key = dimension.casefold()
        if key in conformed:
            return any(binding.fact_group_id == group_id for binding in conformed[key].bindings)
        if key in levels and key not in held[group_id][1]:
            # A hierarchy level: the level rule's own verdict for this group, nothing else.
            from src.semantic.group_dimensions import group_time_level, time_rank

            rank = time_rank(levels[key][1])
            level = group_time_level(
                shape, next(g for g in shape.fact_groups if str(g["id"]) == group_id), model_label="")
            return rank is None or level is None or rank >= level
        return key in held[group_id][1]

    pairs = []
    for measure in measures:
        key = measure.casefold()
        parts = (composite_operands or {}).get(key)
        groups = parts if parts is not None else [g for g, (names, _d) in held.items() if key in names]
        for dimension in dimensions:
            if parts is not None:
                fits = bool(groups) and all(g in held and group_holds(g, dimension) for g in groups)
            else:
                fits = any(group_holds(g, dimension) for g in groups)
            if not fits:
                name = dimension.casefold()
                pairs.append((listed_measures[key], listed_dimensions.get(name)
                              or (conformed[name].name if name in conformed else levels[name][0])))
    return pairs


async def _composite_operand_groups(db, model, shape, bound_measure_ids):
    """Composite measure name -> the fact groups of this model its parts read, or None when unknown."""
    from src.semantic.snapshot_resolver import _composite_definition, _is_composite_measure

    result = {}
    for measure in getattr(shape, "measures", None) or []:
        if str(measure.id) not in bound_measure_ids or not _is_composite_measure(measure):
            continue
        operands, _combine = await _composite_definition(
            db, shape, measure, model_label=model.id, project_id=model.project_id,
        )
        # None: the parts are not all in this model, so their groups are not known here.
        result[str(measure.name).casefold()] = (
            [str(o["fact_group_id"]) for o in operands]
            if all(str(o.get("model_id")) == str(model.id) for o in operands) else None)
    return result
