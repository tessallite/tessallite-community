"""Complete report context for the existing governed compatibility verdict."""
from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException
from sqlglot import exp, parse_one

from shared.connector_qualify import quote_identifier
from shared.semantic.named_set_binding import build_binding_probe_sql
from shared.schemas.measure_kinds import is_composite
from src.api._field_surface import shared_field_rows
from src.api.named_set_visibility import probe_binds_batch


async def contextual_dimensions(
    *, model, rows, surface, co_use, measure_ids, measure_filters=(), dimension_ids,
    context_dimension_ids, filter_dimension_ids, persona, current_user,
    fact_group_id, model_personas, model_fact_groups, expected_deployed_version_id=None,
) -> tuple[dict, bool | None]:
    """Isolated failures cannot veto a larger selection that binds as a whole."""
    filter_measure_ids = {UUID(item["measure_id"]) for item in measure_filters}
    has_active_measure_filters = bool(measure_filters)
    requested_measure_ids = (
        None if measure_ids is None else list(dict.fromkeys(measure_ids))
    )
    query_measure_ids = list(dict.fromkeys([
        *(requested_measure_ids or []), *filter_measure_ids,
    ]))
    measures = {UUID(str(m.id)): m for m in rows.measures}
    dimensions = {UUID(str(d.id)): d for d in rows.dimensions}
    surface_measure_ids = {UUID(mid) for mid in surface["measures"]}
    visible_composites = {
        measure_id for measure_id, measure in measures.items()
        if measure_id in surface_measure_ids and is_composite(measure)
    }
    composite_measure_ids = (
        visible_composites
        if requested_measure_ids is None
        else visible_composites & set(requested_measure_ids)
    )
    contextual = {
        UUID(mid) for group in surface["grouping"]["fact_groups"]
        for mid in group.get("contextual_measure_dimensions", {})
    } & set(query_measure_ids)
    # Composite measures have no local source table. A selected composite is
    # therefore checked through the same router bind probe as contextual
    # measures; an unselected matrix gets one independent probe per visible
    # composite so one failed composite cannot suppress another's result.
    if requested_measure_ids is not None:
        contextual.update(composite_measure_ids)
    if not contextual and not has_active_measure_filters and not composite_measure_ids:
        return co_use, None
    if not (
        context_dimension_ids or filter_dimension_ids or len(query_measure_ids) > 1
        or has_active_measure_filters or composite_measure_ids
    ):
        return co_use, None

    if any(mid not in measures for mid in query_measure_ids) or any(
        did not in dimensions for did in [*context_dimension_ids, *filter_dimension_ids]
    ):
        raise HTTPException(status_code=422, detail="One or more selected fields cannot be found in this model.")

    offered = [*surface["dimensions"], *(field["id"] for field in shared_field_rows(surface))]
    candidates = [UUID(did) for did in offered
                  if dimension_ids is None or UUID(did) in dimension_ids]
    selected_measures = query_measure_ids

    def build_statement(extra_dimensions, statement_measure_ids=None):
        # A bare semantic measure uses its own default aggregation in the
        # binder, including distinct counts, variants and quantiles.
        probe_dimensions = set(context_dimension_ids or ()) | set(extra_dimensions)
        probe_measure_ids = (
            selected_measures if statement_measure_ids is None else statement_measure_ids
        )
        sql = build_binding_probe_sql(
            model_relation=model.slug,
            dimension_columns=[dimensions[did].name for did in sorted(probe_dimensions, key=str)],
            measure_aggregates=[
                quote_identifier("postgresql", measures[mid].name)
                for mid in probe_measure_ids
            ],
        )
        tree = parse_one(sql, read="postgres")
        if filter_dimension_ids:
            tree = tree.where(exp.and_(*[
                exp.Not(this=exp.Is(this=exp.column(dimensions[did].name, quoted=True),
                                   expression=exp.Null()))
                for did in filter_dimension_ids
            ]))
        return tree.sql(dialect="postgres")

    def choices(values):
        return dict(value.split(":", 1) for value in values or [])

    composite_proofs = {}
    if requested_measure_ids is None and composite_measure_ids:
        composite_pairs = [
            (measure_id, candidate)
            for measure_id in sorted(composite_measure_ids, key=str)
            for candidate in candidates
        ]
        composite_proofs = {measure_id: set() for measure_id in composite_measure_ids}
        if composite_pairs:
            composite_statements = [
                build_statement([candidate], [measure_id])
                for measure_id, candidate in composite_pairs
            ]
            composite_verdicts = await probe_binds_batch(
                model_id=model.id, statements=composite_statements,
                persona_id=str(persona.id) if persona else None,
                bearer=current_user.raw_token,
                fact_group_id=str(fact_group_id) if fact_group_id else None,
                model_personas=choices(model_personas),
                model_fact_groups=choices(model_fact_groups),
                expected_deployed_version_id=expected_deployed_version_id,
                require_verdicts=True,
            )
            for (measure_id, candidate), binds in zip(
                composite_pairs, composite_verdicts, strict=True,
            ):
                if binds:
                    composite_proofs[measure_id].add(candidate)

        if not contextual and not has_active_measure_filters:
            return {**co_use, **composite_proofs}, None

    # Prove the actual Values + HAVING request independently of prospective
    # dimension suggestions. This query-level verdict remains meaningful when
    # no measure has a contextual co-use entry or when no dimensions are chosen.
    statements = [build_statement([])] if has_active_measure_filters else []
    statements.extend(build_statement([candidate]) for candidate in candidates)
    verdicts = await probe_binds_batch(
        model_id=model.id, statements=statements,
        persona_id=str(persona.id) if persona else None,
        bearer=current_user.raw_token,
        fact_group_id=str(fact_group_id) if fact_group_id else None,
        model_personas=choices(model_personas), model_fact_groups=choices(model_fact_groups),
        expected_deployed_version_id=expected_deployed_version_id,
        require_verdicts=True,
        **({"measure_filters": [
            {**item, "effective_aggregation": measures[UUID(item["measure_id"])].default_agg}
            for item in measure_filters
        ]} if measure_filters else {}),
    )
    offset = 1 if has_active_measure_filters else 0
    query_compatible = verdicts[0] if has_active_measure_filters else None
    candidate_verdicts = verdicts[offset:]
    proved = {
        candidate for candidate, ok in zip(candidates, candidate_verdicts, strict=True)
        if ok and query_compatible is not False
    }
    narrowed_measure_ids = (
        set(query_measure_ids)
        if has_active_measure_filters else contextual
    )
    return {
        **co_use, **composite_proofs,
        **{mid: proved for mid in narrowed_measure_ids},
    }, query_compatible
