"""Field compatibility contract endpoint."""
from __future__ import annotations

import json
import types
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import select

from shared.auth.project_access import load_scoped_record
from shared.db.models import (
    Dimension,
    Join,
    Measure,
    ModelVersion,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)
from shared.db.session import get_tenant_db
from shared.deploy_resolver_core import malformed_snapshot_families
from shared.security.persona_resolver import persona_includes_hidden
from shared.semantic.model_table_alias import ModelTableAliasError, columns_on_selected_occurrences
from shared.semantic.field_compatibility import (
    deployed_model_rows,
    evaluate_field_compatibility,
)
from src.api._field_surface import (
    bound_field_ids, bound_field_surface, group_dimensions_by_measure, require_target_surface,
    shared_field_rows,
)
from src.api._persona_scope import resolve_effective_persona
from src.api.field_compatibility_context import contextual_dimensions
from src.api._scope import ensure_model_in_project
from src.auth.middleware import CurrentUser, enforce_model_scope, get_current_user
from src.auth.rbac import require_role
from src.deployed_metadata import deployed_metadata_conflict


@dataclass(frozen=True)
class _SemanticRows:
    tables: list[Any]
    columns: list[Any]
    joins: list[Any]
    dimensions: list[Any]
    measures: list[Any]
    user_defined_attributes: list[Any]
    has_fact_groups: bool = False
    # The deployed fact groups with their tables, to place columns on a chosen group's aliases.
    fact_groups: tuple[Any, ...] = ()
    # The deployed declarations of the fields shared by fact groups, for their labels.
    shared_fields: tuple[Any, ...] = ()


router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}",
    tags=["field-compatibility"],
)


@router.get("/field-surface")
async def get_model_field_surface(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID | None = Query(default=None),
    fact_group_id: UUID | None = Query(default=None),
    model_persona: list[str] | None = Query(default=None),
    model_fact_group: list[str] | None = Query(default=None),
    expected_deployed_version_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("viewer"),
    include_composite_operands: bool = False,
) -> dict:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        surface = await bound_field_surface(
            str(model_id), current_user, persona_id=str(persona_id) if persona_id else None,
            fact_group_id=str(fact_group_id) if fact_group_id else None,
            model_personas=model_persona, model_fact_groups=model_fact_group,
            expected_deployed_version_id=str(expected_deployed_version_id) if expected_deployed_version_id else None,
            include_target_availability=True,
            **({"include_composite_operands": True} if include_composite_operands else {}),
        )
        return require_target_surface(surface, model_id=str(model_id),
                                      version_id=str(expected_deployed_version_id) if expected_deployed_version_id else None)
    raise HTTPException(status_code=500, detail="Tenant database session did not yield")


@router.get("/field-compatibility")
async def get_field_compatibility(
    project_id: UUID,
    model_id: UUID,
    persona_id: UUID | None = Query(default=None),
    measure_ids: list[str] | None = Query(default=None),
    dimension_ids: list[str] | None = Query(default=None),
    fact_group_id: UUID | None = Query(default=None),
    model_persona: list[str] | None = Query(default=None),
    model_fact_group: list[str] | None = Query(default=None),
    expected_deployed_version_id: UUID | None = Query(default=None),
    context_dimension_ids: list[str] | None = Query(default=None),
    filter_dimension_ids: list[str] | None = Query(default=None),
    measure_filters: list[str] | None = Query(default=None),
    field_surface_only: bool = Query(default=False),
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("viewer"),
) -> dict:
    """Return the semantic measure/dimension compatibility matrix.

    The route enforces the same model viewer gate as the dimension and measure
    metadata routes. Which fields a persona has is the query router's answer
    (its bound field surface for the caller, the one those routes list from);
    the matrix is evaluated over that surface and decides no availability of
    its own. A field outside the surface is answered like any id the model
    does not hold.

    The matrix follows from the model definition only. Aggregates and pockets
    are not read (Bug-10957): they change how fast a query is answered, never
    which fields can be combined, so the matrix is the same whether or not any
    exist.

    ``field_surface_only`` answers the bound field surface of the deployed
    model alone: judging every pair of a large model takes many seconds, and a
    caller that only lists the fields does not read it.
    """
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    selected_measure_ids = _parse_query_ids(measure_ids, "measure_ids")
    selected_dimension_ids = _parse_query_ids(dimension_ids, "dimension_ids")
    context_ids = _parse_query_ids(context_dimension_ids, "context_dimension_ids") or []
    filter_ids = _parse_query_ids(filter_dimension_ids, "filter_dimension_ids") or []
    parsed_measure_filters = _parse_measure_filters(measure_filters)

    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(
            db, project_id=project_id, model_id=model_id
        )
        if expected_deployed_version_id is not None and model.deployed_version_id != expected_deployed_version_id:
            raise HTTPException(status_code=409, detail="Deployed model changed; reload its field surface")
        if (fact_group_id is not None or model_fact_group or field_surface_only or expected_deployed_version_id is not None) and model.deployed_version_id is None:
            raise HTTPException(status_code=409, detail="Model is not deployed")
        persona = await resolve_effective_persona(
            db,
            current_user=current_user,
            model_id=model_id,
            requested_persona_id=persona_id,
        )
        effective_include_hidden = persona_includes_hidden(persona)
        surface_measure_ids: set[UUID] | None = None
        surface_dimension_ids: set[UUID] | None = None
        # A scoped request takes both families from the one surface read
        # below; asking the router for them here as well would be discarded.
        scoped = bool(
            fact_group_id is not None or model_fact_group
            or expected_deployed_version_id is not None or model_persona or field_surface_only
        )
        semantic_rows = await _load_semantic_rows(
            db, model_id, model.deployed_version_id
        )
        surface = None
        persona_surface = persona is not None and not scoped and not semantic_rows.has_fact_groups
        deployed_default_surface = (
            persona is None and model.deployed_version_id is not None
            and not scoped and not semantic_rows.has_fact_groups
        )
        if persona_surface:
            surface_measure_ids = await bound_field_ids(
                str(model_id), current_user, persona_id=str(persona.id),
                family="measures",
            )
            surface_dimension_ids = await bound_field_ids(
                str(model_id), current_user, persona_id=str(persona.id),
                family="dimensions",
            )

        if scoped or semantic_rows.has_fact_groups or deployed_default_surface:
            surface = require_target_surface(await bound_field_surface(
                str(model_id), current_user,
                persona_id=str(persona.id) if persona else None,
                fact_group_id=str(fact_group_id) if fact_group_id else None,
                model_personas=model_persona, model_fact_groups=model_fact_group,
                expected_deployed_version_id=str(model.deployed_version_id) if model.deployed_version_id else None,
            ), model_id=str(model_id), version_id=str(model.deployed_version_id) if model.deployed_version_id else None)
            if field_surface_only:
                return {"model_id": str(model_id), "field_surface": surface}
            surface_measure_ids = {UUID(value) for value in surface["measures"]}
            surface_dimension_ids = {UUID(value) for value in surface["dimensions"]}
            if semantic_rows.has_fact_groups:
                shared = shared_field_rows(surface, {"conformed_dimensions": semantic_rows.shared_fields})
                surface_dimension_ids.update(UUID(field["id"]) for field in shared)
                semantic_rows = replace(
                    semantic_rows, dimensions=[*semantic_rows.dimensions, *map(_row_obj, shared)],
                )

        # A chosen fact group reaches a dimension table through its own alias;
        # judge join paths on that alias, as the query router does.
        columns = semantic_rows.columns
        group = next((g for g in semantic_rows.fact_groups if str(g.get("id")) == str(fact_group_id)), None)
        if group is not None:
            try:
                columns = columns_on_selected_occurrences(
                    {str(t.id): vars(t) for t in semantic_rows.tables},
                    {str(c.id): vars(c) for c in semantic_rows.columns},
                    [b["model_table_id"] for b in group.get("table_bindings") or []], columns,
                )
            except ModelTableAliasError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Deployed model has invalid table alias: {exc}",
                ) from exc

        co_use = group_dimensions_by_measure(surface) if semantic_rows.has_fact_groups else None
        query_combination_compatible = None
        if co_use is not None:
            co_use, query_combination_compatible = await contextual_dimensions(
                model=model, rows=semantic_rows, surface=surface, co_use=co_use,
                measure_ids=selected_measure_ids,
                measure_filters=parsed_measure_filters,
                dimension_ids=selected_dimension_ids,
                context_dimension_ids=context_ids, filter_dimension_ids=filter_ids,
                persona=persona, current_user=current_user, fact_group_id=fact_group_id,
                model_personas=model_persona, model_fact_groups=model_fact_group,
                expected_deployed_version_id=(
                    str(model.deployed_version_id) if model.deployed_version_id else None
                ),
            )

        filter_measure_ids = list(dict.fromkeys(
            UUID(item["measure_id"]) for item in parsed_measure_filters
        ))
        query_measure_ids = list(dict.fromkeys([
            *(selected_measure_ids or []), *filter_measure_ids,
        ]))
        evaluated_measure_ids = (
            query_measure_ids
            if selected_measure_ids is not None or filter_measure_ids else None
        )

        evaluation = dict(
            model_id=model_id,
            version_id=getattr(model, "deployed_version_id", None),
            measures=semantic_rows.measures,
            dimensions=semantic_rows.dimensions,
            tables=semantic_rows.tables,
            columns=columns,
            joins=semantic_rows.joins,
            user_defined_attributes=semantic_rows.user_defined_attributes,
            surface_measure_ids=surface_measure_ids,
            surface_dimension_ids=surface_dimension_ids,
            surface_dimension_ids_by_measure=co_use,
            include_hidden=effective_include_hidden,
            selected_measure_ids=evaluated_measure_ids,
            selected_dimension_ids=selected_dimension_ids,
        )
        result = evaluate_field_compatibility(**evaluation)
        payload = result.to_dict()
        payload["filter_measure_ids"] = [str(value) for value in filter_measure_ids]
        payload["query_combination_compatible"] = query_combination_compatible
        if query_combination_compatible is False:
            payload["status"] = "incompatible"
        if surface is not None and (scoped or deployed_default_surface):
            payload["field_surface"] = surface
        return payload

    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Tenant database session did not yield",
    )


class FieldSelection(BaseModel):
    """The fields and measure conditions a compatibility question is about."""

    measure_ids: list[str] | None = None
    dimension_ids: list[str] | None = None
    context_dimension_ids: list[str] | None = None
    filter_dimension_ids: list[str] | None = None
    measure_filters: list[str] | None = None
    field_surface_only: bool = False


@router.post("/field-compatibility")
async def read_field_compatibility(
    project_id: UUID,
    model_id: UUID,
    selection: FieldSelection,
    persona_id: UUID | None = Query(default=None),
    fact_group_id: UUID | None = Query(default=None),
    model_persona: list[str] | None = Query(default=None),
    model_fact_group: list[str] | None = Query(default=None),
    expected_deployed_version_id: UUID | None = Query(default=None),
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("viewer"),
) -> dict:
    """Return the same matrix as the GET, for a selection sent in the body.

    A web address cannot hold the field ids of a large model (Bug-19523).
    """
    return await get_field_compatibility(
        project_id=project_id, model_id=model_id, persona_id=persona_id,
        fact_group_id=fact_group_id, model_persona=model_persona, model_fact_group=model_fact_group,
        expected_deployed_version_id=expected_deployed_version_id,
        current_user=current_user, _=None, **selection.model_dump(),
    )


async def _load_semantic_rows(
    db,
    model_id: UUID,
    deployed_version_id: UUID | None,
) -> _SemanticRows:
    """The model definition the matrix is evaluated over.

    A deployed model is read from its deployed version and from nothing else;
    when that version cannot be read the request is refused rather than
    answered from the draft rows. A model that was never deployed is read from
    its draft rows. The query router follows the same rule
    (``shared.semantic.field_compatibility.deployed_model_rows``).
    """
    if deployed_version_id is not None:
        version = await load_scoped_record(db, ModelVersion, deployed_version_id, model_id=model_id)
        if version is None:
            raise deployed_metadata_conflict("The deployed model version could not be found.")
        snapshot = version.snapshot_json
        rows = deployed_model_rows(snapshot)
        if rows is None or malformed_snapshot_families(snapshot, ("fact_groups",)):
            raise deployed_metadata_conflict()
        fact_groups = tuple(snapshot.get("fact_groups") or ())
        return _SemanticRows(
            has_fact_groups=bool(fact_groups),
            fact_groups=fact_groups,
            shared_fields=tuple(snapshot.get("conformed_dimensions") or ()),
            **{family: [_row_obj(row) for row in family_rows] for family, family_rows in rows.items()},
        )

    tables = await _load_scalars(
        db, select(ModelTable).where(ModelTable.model_id == model_id)
    )
    columns = await _load_scalars(
        db,
        select(ModelColumn).where(
            ModelColumn.model_table_id.in_([table.id for table in tables])
        ),
    )
    joins = await _load_scalars(db, select(Join).where(Join.model_id == model_id))
    dimensions = await _load_scalars(
        db, select(Dimension).where(Dimension.model_id == model_id)
    )
    measures = await _load_scalars(
        db, select(Measure).where(Measure.model_id == model_id)
    )
    udas = await _load_scalars(
        db,
        select(UserDefinedAttribute).where(UserDefinedAttribute.model_id == model_id),
    )
    return _SemanticRows(
        tables=tables,
        columns=columns,
        joins=joins,
        dimensions=dimensions,
        measures=measures,
        user_defined_attributes=udas,
    )


def _row_obj(row: dict[str, Any]) -> Any:
    return types.SimpleNamespace(**row)


async def _load_scalars(db, stmt) -> list:
    result = await db.execute(stmt)
    return list(result.scalars().all())


def _parse_measure_filters(values: list[str] | None) -> list[dict[str, Any]]:
    """Decode active Excel grouped-measure predicates from repeated query params."""
    parsed: list[dict[str, Any]] = []
    for raw in values or []:
        try:
            item = json.loads(raw)
            measure_id = UUID(str(item["measureId"]))
            operator = item["operator"]
            filter_values = item["values"]
            if (not isinstance(operator, str) or not operator
                    or not isinstance(filter_values, list)
                    or not filter_values
                    or any(not isinstance(value, (str, int, float, bool)) for value in filter_values)):
                raise ValueError("invalid measure filter")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="measure_filters must contain active measure predicate objects",
            ) from exc
        parsed.append({
            "measure_id": str(measure_id),
            "operator": operator,
            "values": filter_values,
        })
    return parsed


def _parse_query_ids(values: list[str] | None, param_name: str) -> list[UUID] | None:
    if not values:
        return None
    out: list[UUID] = []
    for value in values:
        for raw in str(value).split(","):
            raw = raw.strip()
            if not raw:
                continue
            try:
                out.append(UUID(raw))
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"{param_name} must contain UUID values",
                )
    return out
