"""Batch catalogue projections; binding remains the authority for every field."""
from __future__ import annotations


from collections.abc import Awaitable, Callable
import logging
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlglot import exp

from shared.connector_qualify import identifier_node
from shared.semantic.sql_nodes import fragment, render

logger = logging.getLogger(__name__)


def field_column(name: str) -> exp.Column:
    return exp.Column(this=identifier_node(name))


def probe_sql(
    model_slug: str, projection: list[exp.Expression], *,
    present: list[str] | None = None, group_by: str | None = None,
    predicates: list[exp.Expression] | None = None,
) -> str:
    """``SELECT <projection> FROM <model> [WHERE <field> IS NOT NULL ...] [GROUP BY <key>] LIMIT 0``.

    A nonexecuting probe: binding it proves the fields, it never reads rows.
    """
    query = exp.select(*projection).from_(exp.Table(this=identifier_node(model_slug)))
    if present:
        query = query.where(*(exp.Not(this=exp.Is(this=field_column(name), expression=exp.Null())) for name in present))
    if predicates:
        query = query.where(*predicates)
    if group_by is not None:
        query = query.group_by(field_column(group_by))
    return render(query.limit(0))


def _log_omission(model_id: str, kind: str, identity: str, reason: Any) -> None:
    logger.warning("Field surface omitted %s model=%s id=%s reason=%s",
                   kind, model_id, identity, reason)


class FieldIdentity(BaseModel):
    id: str
    name: str


class FactGroupSurface(FieldIdentity):
    slug: str = ""  # the deployed slug: the name a catalogue of this group is published under
    measures: list[FieldIdentity] = Field(default_factory=list)
    dimensions: list[FieldIdentity] = Field(default_factory=list)
    # A measure that binds only together with a dimension is usable with the
    # dimensions it was proved with, not with every dimension of the group.
    # A measure listed with an empty list has no proof without a group choice
    # and pairs with none. A measure absent here was proved on its own and
    # pairs with all of them.
    contextual_measure_dimensions: dict[str, list[str]] = Field(default_factory=dict)


class ConformedFieldBinding(BaseModel):
    fact_group_id: str
    dimension: FieldIdentity


class ConformedFieldSurface(FieldIdentity):
    data_type: str | None = None
    time_grain: str | None = None
    is_time_dim: bool = False
    # Conformed names bind explicitly; the model's ordinary star publishes
    # its own dimensions rather than a second name for the same field.
    is_star_column: bool = False
    bindings: list[ConformedFieldBinding] = Field(default_factory=list)


class FieldGrouping(BaseModel):
    mode: Literal["single", "multiple", "chosen", "unavailable"]
    fact_groups: list[FactGroupSurface] = Field(default_factory=list)
    conformed_dimensions: list[ConformedFieldSurface] = Field(default_factory=list)


async def split_refused_batches(
    fields: list[Any], probe: Callable[[list[Any]], Awaitable[Any | None]],
) -> list[tuple[list[Any], Any]]:
    """Keep successful governed proofs, splitting only a refused batch.

    One bad item among n needs at most 2 * ceil(log2(n)) extra checks:
    at each level only its half fails and both halves are proved. If many
    combinations fail, the full binary tree is bounded by 2*n - 1 checks.
    The probe owns refusal classification; security/configuration errors
    propagate immediately. Hierarchy items retain all of their levels.
    """
    if not fields:
        return []
    proved = await probe(fields)
    if proved is not None:
        return [(fields, proved)]
    if len(fields) == 1:
        return []
    middle = len(fields) // 2
    left = await split_refused_batches(fields[:middle], probe)
    return left + await split_refused_batches(fields[middle:], probe)


def _identities(ids: list[str], names: list[str]) -> list[FieldIdentity]:
    return sorted((FieldIdentity(id=identity, name=name)
                   for identity, name in zip(ids, names, strict=True)),
                  key=lambda field: (field.name, field.id))


def _contextual_dimensions(group: FactGroupSurface, proved: dict[str, set[str]]) -> FactGroupSurface:
    measure_ids = {field.id for field in group.measures}
    group.contextual_measure_dimensions = {
        identity: [field.id for field in group.dimensions if field.id in dimension_ids]
        for identity, dimension_ids in proved.items() if identity in measure_ids
    }
    return group


def grouping_from_bound_groups(
    shape: Any, surfaces: dict[str, Any], *, model_id: str, chosen: bool,
    contextual: dict[str, dict[str, set[str]]] | None = None,
) -> FieldGrouping:
    """Attach declared labels/mappings only to successful group projections."""
    from src.ir.logical_query import SemanticBindingError
    from src.semantic.snapshot_resolver import resolve_conformed_binding

    groups = sorted((_contextual_dimensions(FactGroupSurface(
        id=str(group["id"]), name=str(group["name"]), slug=str(group.get("slug") or ""),
        measures=_identities(surface.measures, surface.measure_names),
        dimensions=_identities(surface.dimensions, surface.dimension_names),
    ), (contextual or {}).get(str(group["id"]), {})) for group in shape.fact_groups
        if (surface := surfaces.get(str(group["id"]))) is not None and surface.measures),
        key=lambda group: (group.name, group.id))
    conformed = []
    for identity in shape.conformed_dimensions:
        bindings = []
        kinds = set()
        grains = set()
        time_flags = set()
        for group in groups:
            dimensions = {field.id: field for field in group.dimensions}
            for binding_id, binding in shape.conformed_bindings_by_id.items():
                if (str(binding.get("fact_group_id")) != group.id
                        or str(binding.get("conformed_dimension_id")) != str(identity["id"])):
                    continue
                dimension = dimensions.get(str(binding.get("dimension_id")))
                if dimension is None:
                    continue
                try:
                    resolved = resolve_conformed_binding(
                        shape=shape, binding_id=binding_id, model_id=model_id,
                        fact_group_id=group.id, model_label=model_id,
                        conformed_dimension_id=identity["id"], grain_rank=0,
                    )
                except SemanticBindingError as exc:
                    _log_omission(model_id, "conformed binding", str(binding_id), exc)
                    continue
                row = shape.dimensions_by_id[dimension.id]
                kinds.add(resolved.key_data_type)
                grains.add(getattr(row, "time_grain", None))
                time_flags.add(bool(getattr(row, "is_time_dim", False)))
                bindings.append(ConformedFieldBinding(fact_group_id=group.id, dimension=dimension))
        if bindings and (len(kinds) != 1 or len(grains) != 1):
            _log_omission(model_id, "conformed dimension", str(identity["id"]),
                          "bindings disagree on data type or time grain")
        if bindings and len(kinds) == 1 and len(grains) == 1:
            conformed.append(ConformedFieldSurface(
                id=str(identity["id"]), name=str(identity["name"]),
                data_type=next(iter(kinds)), time_grain=next(iter(grains)),
                # Bug-11741: a time field only where every binding declares one.
                is_time_dim=time_flags == {True}, bindings=bindings,
            ))
    return FieldGrouping(
        mode="chosen" if chosen else "multiple" if len(groups) > 1 else "single" if groups else "unavailable",
        fact_groups=groups,
        conformed_dimensions=sorted(conformed, key=lambda field: (field.name, field.id)),
    )


async def batched_field_surface(
    *, model: Any, shape: Any, db: Any, principal: Any,
    current_user: Any, persona: Any, include_hidden: bool,
    unbindable_field_ids: frozenset[str], fact_group_id: str | None,
    model_fact_groups: dict[str, str] | None,
):
    """Schedule by the existing group owner; advertise only explained fields.

    Metadata partitions work, never grants a field. Each batch is an ordinary
    nonexecuting persona-bound projection with the selected group. It includes
    explicit filters so their identities have their own governed proof.
    """
    from shared.schemas.measure_kinds import is_time_variant
    from src.api.field_surface_schedule import group_schedule, merge_surfaces as merge
    from src.api import field_surface as field_surface_mod
    from src.api.query_contracts import ExecuteRequest
    from src.api.query_contracts import FieldSurface
    from types import SimpleNamespace
    from src.ir.logical_query import UnsupportedComposedQueryError
    from src.semantic.binder import _is_semantic_object_hidden

    schedule = await group_schedule(
        model=model, shape=shape, db=db, principal=principal,
        current_user=current_user, persona=persona, include_hidden=include_hidden,
        unbindable_field_ids=unbindable_field_ids, fact_group_id=fact_group_id,
        model_fact_groups=model_fact_groups,
    )
    native, dimensions = schedule.native, schedule.dimensions
    measure_groups, slots = schedule.measure_groups, schedule.slots
    probe, prove = schedule.probe, schedule.prove
    measure_sql, scalar_sql = schedule.measure_sql, schedule.scalar_sql
    surfaces = {}
    flat_surfaces = {}
    scalar_ids = set()
    shared_proofs = {}
    contexts = []
    # group id -> contextual measure id -> dimension ids it was proved with
    contextual_dimensions = {}
    # Adding a dimension can only narrow which fact group answers a measure.
    # A measure refused on its own for any other reason is refused with every
    # dimension too, so only a fact-group refusal is retried in context.
    settleable = set()

    def note_refusal(part, exc):
        if len(part) == 1 and isinstance(exc.__cause__, UnsupportedComposedQueryError):
            settleable.add(str(part[0].id))

    def dimension_columns(fields):
        return [field_column(field.name) for field in fields]

    def present(fields):
        return [field.name for field in fields]

    # The router chooses the fact group from the whole request. A measure of
    # several groups is therefore proved on its own for the flat list of an
    # unchosen request: in a batch, a companion could settle its group and
    # make it look usable alone. Batches are used where the group is fixed:
    # a chosen group, or measures that belong to one group only.
    for group_id, (group_measures, _) in slots.items():
        surface = FieldSurface(measures=[], dimensions=[], hierarchies=[])
        flat = FieldSurface(measures=[], dimensions=[], hierarchies=[])
        ordinary = [field for field in group_measures if not is_time_variant(field)]
        variants = [field for field in group_measures if is_time_variant(field)]
        overlapping = [field for field in ordinary if fact_group_id is None
                       and len(measure_groups[str(field.id)]) > 1]
        scalars = [field for field in ordinary if field not in overlapping]
        if scalars:
            proved = await prove(scalars, group_id, scalar_sql, on_refused=note_refusal)
            merge(surface, proved)
            merge(flat, proved)
        for field in overlapping:
            if str(field.id) not in shared_proofs:
                shared_proofs[str(field.id)] = await prove([field], None, scalar_sql,
                                                           on_refused=note_refusal)
            merge(flat, shared_proofs[str(field.id)])
        if overlapping:
            merge(surface, await prove(overlapping, group_id, scalar_sql))
        if variants:
            shared_variants = [field for field in variants if fact_group_id is None
                               and len(measure_groups[str(field.id)]) > 1]
            unique_variants = [field for field in variants if field not in shared_variants]
            for fields, shared in ((unique_variants, False), (shared_variants, True)):
                if not fields:
                    continue
                def variant_sql(part):
                    return probe_sql(model.slug, dimension_columns(part))
                if shared:
                    for field in fields:
                        if str(field.id) not in shared_proofs:
                            shared_proofs[str(field.id)] = await prove([field], None, variant_sql, raw=True)
                        merge(flat, shared_proofs[str(field.id)])
                    merge(surface, await prove(fields, group_id, variant_sql, raw=True))
                else:
                    proved = await prove(fields, fact_group_id, variant_sql, raw=True)
                    merge(flat, proved)
                    merge(surface, proved)
        scalar_ids.update(flat.measures)
        surfaces[group_id], flat_surfaces[group_id] = surface, flat

    for group_id, (group_measures, group_dimensions) in slots.items():
        surface, flat = surfaces[group_id], flat_surfaces[group_id]
        # Measures that failed standalone proof are tried with a dimension of
        # this group, regardless of declaration order. This is a scheduling
        # rule; the projection below is still the sole proof.
        prefix = [field for field in group_measures if str(field.id) not in scalar_ids
                  and str(field.id) in settleable and not is_time_variant(field)]
        visible_dimensions = [field for field in group_dimensions if include_hidden
                              or not _is_semantic_object_hidden(field, shape.hidden_column_ids)]
        if prefix and visible_dimensions:
            # A measure that binds only together with a dimension pairs with
            # exactly the dimensions it binds with, and the grouping publishes
            # that list as complete. So it is asked next to every visible
            # dimension of the group, not only until one binds: its listing
            # and its pairings do not depend on declaration order. Measures
            # of one group share one request per dimension. A measure of
            # several groups in an unchosen request is asked on its own, so
            # a companion measure cannot settle its group for it: it is listed
            # by its id with exactly the dimensions proved for it.
            shared = [field for field in prefix if fact_group_id is None
                      and len(measure_groups[str(field.id)]) > 1]
            batches = [[field] for field in shared]
            if len(shared) < len(prefix):
                batches.append([field for field in prefix if field not in shared])
            for anchor in visible_dimensions:
                def contextual_sql(fields, key=anchor.name):
                    return probe_sql(
                        model.slug, [field_column(key), *(fragment(measure_sql(field)) for field in fields)],
                        group_by=key,
                    )
                for batch in batches:
                    proved = await prove(batch, fact_group_id, contextual_sql)
                    if proved is None:
                        continue
                    contexts.append((dimensions.index(anchor), proved))
                    merge(surface, proved)
                    merge(flat, proved)
                    for identity in {str(field.id) for field in batch}.intersection(proved.measures):
                        contextual_dimensions.setdefault(group_id, {}).setdefault(
                            identity, set()).update(proved.dimensions)
        # A measure listed for this group without any proof that holds when
        # no group is chosen (it bound only with this group forced) pairs with
        # no dimension: an explicit empty list, never "every dimension".
        # A chosen group is the caller's own choice: its proofs stand as made.
        if fact_group_id is None:
            for identity in surface.measures:
                if identity not in scalar_ids:
                    contextual_dimensions.setdefault(group_id, {}).setdefault(identity, set())
        if visible_dimensions:
            def combined_sql(fields):
                visible = [field for field in fields if field in visible_dimensions]
                return probe_sql(model.slug, dimension_columns(visible) or [exp.Count(this=exp.Star())],
                                  present=present(fields))
            # Split the predicates with their fields too: retaining every
            # filter in each half would let one refused filter poison them all.
            for fields, proved in await split_refused_batches(
                group_dimensions, lambda part: probe(combined_sql(part), group_id),
            ):
                filters_only = not any(field in visible_dimensions for field in fields)
                merge(surface, proved, filters_only=filters_only)
                merge(flat, proved, filters_only=filters_only)
            missing = [field for field in visible_dimensions if str(field.id) not in surface.dimensions]
            proved = await prove(missing, group_id,
                                 lambda part: probe_sql(model.slug, dimension_columns(part)))
            merge(surface, proved)
            merge(flat, proved)
        missing_filters = [field for field in group_dimensions if str(field.id) not in surface.filter_dimensions]
        if missing_filters:
            proved = await prove(missing_filters, group_id,
                                 lambda part: probe_sql(model.slug, [exp.Count(this=exp.Star())],
                                                         present=present(part)),
                                 filters_only=True)
            merge(surface, proved, filters_only=True)
            merge(flat, proved, filters_only=True)
        # A filter can be usable only together with a measure that itself
        # binds only in context. Prove it with that measure.
        for measure in prefix:
            missing_filters = [field for field in group_dimensions
                               if str(field.id) not in surface.filter_dimensions]
            if not missing_filters:
                break
            measure_expression = measure_sql(measure)
            proved = await prove(missing_filters, group_id,
                                 lambda part: probe_sql(model.slug, [fragment(measure_expression)],
                                                         present=present(part)),
                                 filters_only=True)
            merge(surface, proved, filters_only=True)
            merge(flat, proved, filters_only=True)

    result = FieldSurface(measures=[], dimensions=[], hierarchies=[])
    for surface in flat_surfaces.values():
        merge(result, surface)
    # The flat lists keep the model's own field order, so a client's list
    # does not change between two builds. The grouping has its own name order.
    for candidates, ids, names in ((native, "measures", "measure_names"),
                                   (dimensions, "dimensions", "dimension_names")):
        bound = dict(zip(getattr(result, ids), getattr(result, names), strict=True))
        ordered = [str(field.id) for field in candidates if str(field.id) in bound]
        if ids == "measures":
            ordered = [identity for identity in ordered if identity in scalar_ids]
            for _, context in sorted(contexts, key=lambda item: item[0]):
                ordered.extend(identity for identity in context.measures if identity not in ordered)
        setattr(result, ids, ordered)
        setattr(result, names, [bound[identity] for identity in ordered])
    result.filter_dimensions = [str(field.id) for field in dimensions
                                if str(field.id) in result.filter_dimensions]
    result.hierarchies = await field_surface_mod._bound_hierarchy_ids(
        SimpleNamespace(deployed_shape=shape, model=model),
        ExecuteRequest(model_id=str(model.id), raw_query="", protocol="jdbc",
                              include_hidden=include_hidden, fact_group_id=fact_group_id,
                              model_fact_groups=model_fact_groups),
        db, principal, schedule.persona_id, persona,
    )
    if shape.fact_groups:
        result.grouping = grouping_from_bound_groups(shape, surfaces, model_id=str(model.id),
                                                   chosen=fact_group_id is not None,
                                                   contextual=contextual_dimensions)
    return result
