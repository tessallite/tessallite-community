"""Prove complete hierarchy projections in batches of one deployed group."""
from __future__ import annotations


from fastapi import HTTPException

from sqlglot import exp

from src.api.field_surface_groups import field_column, probe_sql, split_refused_batches


async def bound_hierarchy_ids(bound, body, db, principal, persona_id, persona):
    from src.api import field_compatibility as field_compat
    from src.api import field_surface as field_surface_mod
    from src.api.query_contracts import ExecuteRequest
    from src.security import persona_gate
    from types import SimpleNamespace
    from src.api import query_parameters
    from src.ir.logical_query import SemanticBindingError
    from src.semantic.snapshot_resolver import _dimension_families, _fact_group_families

    shape = bound.deployed_shape
    if not shape.hierarchy_rows:
        return []
    model = bound.model
    namespace_body = ExecuteRequest(model_id=body.model_id,
        raw_query=probe_sql(model.slug, [exp.Star()]), protocol="jdbc", include_hidden=True)
    namespace = await persona_gate.bind_query_with_persona_surface(
        query_parameters._parse(namespace_body), db, persona=persona, persona_id=persona_id,
        include_hidden=True, defer_fact_group_selection=True,
        preparation_memo=field_compat.request_preparation_memo.get(),
    )
    names = namespace.resolved_dimensions_by_name
    folded_names = {name.casefold(): dimension for name, dimension in names.items()}
    invalid = await field_surface_mod._fields_over_invalid_attributes(
        db, SimpleNamespace(measures=[], dimensions=list(names.values())),
    )
    candidates = []
    for hierarchy in shape.hierarchy_rows:
        level_names = [f"{hierarchy['name']}.{level['name']}" for level in hierarchy.get("levels", [])]
        levels = [names.get(name) or folded_names.get(name.casefold()) for name in level_names]
        # These candidates are this persona's actual bound namespace, not a
        # comparison of its allow-list to the complete model. A returned
        # hierarchy still needs the complete governed projection below.
        if not levels or any(level is None or str(level.id) in invalid for level in levels):
            continue
        try:
            families = set().union(*(_dimension_families(shape, level, model_label=model.id) for level in levels))
        except SemanticBindingError:
            # Preserve the old per-hierarchy refusal for an incomplete key;
            # it cannot grant a field or poison other complete projections.
            continue
        candidates.append((str(hierarchy["id"]), level_names, families))
    groups = _fact_group_families(shape, model_label=model.id)
    if not groups:
        groups = {None: set().union(*(families for _, _, families in candidates))}
    proved = set()
    async def probe(batch):
        projection_names = tuple(dict.fromkeys(name for _, names in batch for name in names))
        projection = [field_column(name) for name in projection_names]
        try:
            explained = await field_surface_mod._field_surface_explain(
                ExecuteRequest(model_id=body.model_id,
                    raw_query=probe_sql(model.slug, projection), protocol="jdbc",
                    persona_id=persona_id, include_hidden=body.include_hidden,
                    fact_group_id=body.fact_group_id, model_fact_groups=body.model_fact_groups,
                    model_personas=body.model_personas, force_route="source"),
                db, principal=principal, persona_id=persona_id, persona=persona,
                include_trace=False,
            )
        except HTTPException as exc:
            if exc.status_code == 403 or field_surface_mod._is_plain_bind_refusal(exc):
                return None
            raise
        if explained.requested_dimensions != list(projection_names):
            return None
        return explained

    def covering(required):
        return sum(required.issubset(families) for families in groups.values())

    async def prove(batch):
        # Split whole hierarchies, never levels: a complete hierarchy must
        # bind on its own before its identity can be advertised.
        for fields, _ in await split_refused_batches(batch, probe):
            proved.update(identity for identity, _ in fields)

    # The router chooses the fact group from the whole request. With no group
    # chosen, a hierarchy that several groups cover is proved on its own: in a
    # batch, a companion could settle its group and make it look usable alone.
    chosen = body.fact_group_id is not None
    seen_projections = set()
    for group_id, families in groups.items():
        if chosen and group_id != body.fact_group_id:
            continue
        batch = [(identity, names) for identity, names, required in candidates
                 if required.issubset(families) and (chosen or covering(required) == 1)]
        projection_names = tuple(dict.fromkeys(name for _, names in batch for name in names))
        if not projection_names or projection_names in seen_projections:
            continue
        seen_projections.add(projection_names)
        await prove(batch)
    if not chosen:
        for identity, names, required in candidates:
            if covering(required) > 1:
                await prove([(identity, names)])
    return [str(row["id"]) for row in shape.hierarchy_rows if str(row["id"]) in proved]
