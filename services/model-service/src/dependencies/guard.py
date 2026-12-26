"""Unified impact guard for destructive model mutations (Bug-7787, Phase 3).

Evaluates the impact of a proposed delete against the model dependency graph
and returns a guard decision. Delete endpoints call ``evaluate_delete_impact``
BEFORE executing the delete. If the decision is ``blocked`` or
``blocked_unresolved``, the endpoint returns a 409 with the impact response
embedded in a ``ModelDependencyConflict`` envelope. If
``acknowledgement_required``, the endpoint checks the acknowledged analysis ID
and returns the fresh report on a mismatch.

This module is the single source of truth for the guard decision. It does NOT
replace post-delete executors (persona strip, soft-reference purge,
revalidation) — those run after the guard allows the action.

Read-only: this module NEVER writes and NEVER touches a source/target DB.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional
from collections.abc import Iterable
from uuid import UUID

from fastapi import HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from sqlalchemy import select

from shared.db.models import (
    ConformedDimension,
    Dimension,
    FactGroup,
    FactGroupDimensionBinding,
    FactGroupTableBinding,
    Measure,
    Model,
    ModelColumn,
    ProjectCrossModelRecipe,
)
from shared.model_dependency.graph import build_graph
from shared.model_dependency.impact import simulate_delete
from shared.model_dependency.types import NodeKey, ObjectType
from shared.recipes.schema import program_operand_model_ids
from shared.semantic.model_validator import (
    SHARED_CALCULATION,
    composite_measure_reason,
    shared_calculation_reason,
)
from shared.schemas.domains.model_impact import ModelDependencyConflict
from src.dependencies.loader import ModelDependencyLoader
from src.dependencies.relationships import relationship_removal_graph
from src.dependencies.presentation import analysis_digest, guard_decision
from src.dependencies.presentation import build_response as _build_response

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CompositeMeasureUse:
    """A composite measure that computes from a fact group, and its home model."""

    measure_id: UUID
    measure_name: str
    model_id: UUID
    model_name: str


@dataclass(frozen=True)
class SharedCalculationUse:
    """A shared calculation that is not a composite measure and computes from
    a fact group, with the models it computes from."""

    recipe_id: UUID
    name: str
    model_ids: tuple[UUID, ...]


# Header the client sends to acknowledge a soft-degrade impact.
_ACK_HEADER = "X-Impact-Acknowledged"


def _id_strings(values: Iterable[UUID]) -> set[str]:
    return {str(value) for value in values}


async def assert_no_typed_program_references(
    db,
    *,
    project_id: UUID,
    model_id: UUID,
    fact_group_ids: Iterable[UUID] = (),
    measure_ids: Iterable[UUID] = (),
    binding_ids: Iterable[UUID] = (),
    conformed_dimension_ids: Iterable[UUID] = (),
    operation: str = "change this declaration",
) -> None:
    """Reject a destructive/identity-changing write used by a typed program.

    The existing ``ModelDependencyLoader`` owns live-draft reference discovery;
    this guard only maps its typed UUID projection to the requested mutation.
    No JSON reference index or second catalog is maintained here.
    """
    target_ids = {
        "FactGroup": _id_strings(fact_group_ids),
        "measure": _id_strings(measure_ids),
        "conformed binding": _id_strings(binding_ids),
        "ConformedDimension": _id_strings(conformed_dimension_ids),
    }
    target_ids = {label: ids for label, ids in target_ids.items() if ids}
    if not target_ids:
        return

    loader = ModelDependencyLoader(db)
    await loader.load(project_id, model_id)
    blockers: list[str] = []
    for row in loader.semantic_program_references():
        refs = row.references
        matches = []
        if target_ids.get("FactGroup", set()) & set(refs.fact_group_ids):
            matches.append("FactGroup")
        if target_ids.get("measure", set()) & set(refs.measure_ids):
            matches.append("measure")
        if target_ids.get("conformed binding", set()) & set(refs.binding_ids):
            matches.append("conformed binding")
        if target_ids.get("ConformedDimension", set()) & set(refs.conformed_dimension_ids):
            matches.append("ConformedDimension")
        if matches:
            blockers.append(
                f"'{row.recipe_name}' ({row.recipe_id}) -> {', '.join(matches)}"
            )
    if blockers:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot {operation}; a shared calculation still references "
                + "; ".join(blockers)
                + ". Update or remove that declaration first."
            ),
        )


async def typed_program_uses(
    db,
    *,
    project_id: UUID,
    fact_group_ids: Iterable[UUID] = (),
    measure_ids: Iterable[UUID] = (),
) -> tuple[list[CompositeMeasureUse], list[SharedCalculationUse]]:
    """Find project calculations that use the given declarations and their homes."""
    target_groups = set(fact_group_ids)
    target_measures = set(measure_ids)
    references = await ModelDependencyLoader(db).load_semantic_program_references(project_id)
    referring = {
        row.recipe_id: row.recipe_name
        for row in references
        if any(UUID(group_id) in target_groups for group_id in row.references.fact_group_ids)
        or any(UUID(measure_id) in target_measures for measure_id in row.references.measure_ids)
    }
    if not referring:
        return [], []
    homes = (
        await db.execute(
            select(Measure, Model)
            .join(Model, Model.id == Measure.model_id)
            .where(
                Model.project_id == project_id,
                Measure.semantic_program_id.in_([UUID(r) for r in referring]),
            )
            .order_by(Model.slug, Measure.name)
        )
    ).all()
    composites = [
        CompositeMeasureUse(
            measure_id=measure.id,
            measure_name=measure.name,
            model_id=model.id,
            model_name=model.display_name or model.slug,
        )
        for measure, model in homes
    ]
    with_home = {str(measure.semantic_program_id) for measure, _model in homes}
    others: list[SharedCalculationUse] = []
    for rid, name in sorted(referring.items(), key=lambda item: (item[1], item[0])):
        if rid in with_home:
            continue
        recipe = await db.get(ProjectCrossModelRecipe, UUID(rid))
        others.append(
            SharedCalculationUse(
                recipe_id=UUID(rid),
                name=name,
                model_ids=tuple(
                    sorted(
                        (
                            UUID(m)
                            for m in program_operand_model_ids(
                                getattr(recipe, "semantic_program", None)
                            )
                        ),
                        key=str,
                    )
                ),
            )
        )
    return composites, others


async def unresolved_composite_measures(
    db, composites: Iterable[CompositeMeasureUse]
) -> set[UUID]:
    """Ids of the composite measures that cannot be computed from the live rows.

    The verdict is the model validator's (``composite_measure_reason``), the
    same one Model Health shows.
    """
    broken: set[UUID] = set()
    for use in composites:
        measure = await db.get(Measure, use.measure_id)
        if measure is not None and await composite_measure_reason(db, measure):
            broken.add(use.measure_id)
    return broken


async def unresolved_shared_calculations(
    db, project_id: UUID, calculations: Iterable[SharedCalculationUse]
) -> set[UUID]:
    """Ids of the shared calculations that cannot be computed from the live rows.

    The verdict is the model validator's (``shared_calculation_reason``), the
    same one Model Health shows.
    """
    broken: set[UUID] = set()
    for use in calculations:
        recipe = await db.get(ProjectCrossModelRecipe, use.recipe_id)
        if recipe is not None and await shared_calculation_reason(
            db, project_id, recipe.semantic_program, kind=SHARED_CALCULATION
        ):
            broken.add(use.recipe_id)
    return broken


async def assert_no_declaration_table_references(
    db,
    *,
    model_id: UUID,
    table_ids: Iterable[UUID],
    operation: str = "delete these tables",
) -> None:
    """Preflight table/source deletion against Phase 1 declarations.

    These are the same authoritative rows used by authoring and snapshot
    publication. The check runs before existing table cleanup, so a refusal
    leaves the transaction untouched and cannot surface as a raw RESTRICT FK
    failure.
    """
    ids = set(table_ids)
    if not ids:
        return
    blockers: list[str] = []
    group_bindings = (
        await db.execute(
            select(FactGroupTableBinding.id, FactGroup.name)
            .join(FactGroup, FactGroup.id == FactGroupTableBinding.fact_group_id)
            .where(
                FactGroup.model_id == model_id,
                FactGroupTableBinding.model_table_id.in_(ids),
            )
            .order_by(FactGroup.name, FactGroupTableBinding.id)
        )
    ).all()
    blockers.extend(
        f"FactGroup '{name}' table binding ({binding_id})"
        for binding_id, name in group_bindings
    )

    conformed_bindings = (
        await db.execute(
            select(
                FactGroupDimensionBinding.id,
                ConformedDimension.name,
            )
            .join(
                ConformedDimension,
                ConformedDimension.id
                == FactGroupDimensionBinding.conformed_dimension_id,
            )
            .join(Model, Model.id == FactGroupDimensionBinding.model_id)
            .join(
                Dimension,
                Dimension.id == FactGroupDimensionBinding.dimension_id,
            )
            .join(ModelColumn, ModelColumn.id == Dimension.source_column_id)
            .where(
                FactGroupDimensionBinding.model_id == model_id,
                Dimension.model_id == model_id,
                ConformedDimension.project_id == Model.project_id,
                ModelColumn.model_table_id.in_(ids),
            )
            .order_by(ConformedDimension.name, FactGroupDimensionBinding.id)
        )
    ).all()
    blockers.extend(
        f"ConformedDimension '{name}' binding ({binding_id}) source column"
        for binding_id, name in conformed_bindings
    )
    if blockers:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot {operation}; authored declarations reference the target: "
                + "; ".join(blockers)
                + ". Update or remove those declarations first."
            ),
        )


def _acknowledged_analyses(request: Optional[Request]) -> set[str]:
    if request is None:
        return set()
    return {value.strip() for value in request.headers.get(_ACK_HEADER, "").split(",")}


def acknowledgement_required(message: str, **details) -> HTTPException:
    """The 409 that asks the caller to confirm *message* before the change."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "IMPACT_ACKNOWLEDGEMENT_REQUIRED",
            "message_key": "impactGuard.acknowledgementRequired",
            "message": message,
            **details,
        },
    )


def confirm_impact_change(request: Optional[Request], scope: tuple, message: str, **details) -> None:
    """Make the existing confirmation for an edit specific to its observed effects."""
    analysis_id = analysis_digest(jsonable_encoder({
        "scope": scope, "message": message, "effects": details,
    }))
    if analysis_id not in _acknowledged_analyses(request):
        raise acknowledgement_required(message, analysis_id=analysis_id, **details)


@dataclass(frozen=True)
class DeleteImpactApproval:
    """The targets checked together before any write in this transaction."""

    transaction: object
    project_id: UUID
    model_id: UUID
    targets: frozenset[tuple[str, UUID]]

    def covers(self, db, project_id: UUID, model_id: UUID, target: tuple[str, UUID]) -> bool:
        return (
            self.transaction is not None
            and db.sync_session.get_transaction() is self.transaction
            and (project_id, model_id) == (self.project_id, self.model_id)
            and target in self.targets
        )


async def evaluate_delete_impact(
    db,
    tenant_id: str,
    project_id: UUID,
    model_id: UUID,
    object_type: str,
    object_id: UUID,
    request: Optional[Request] = None,
    *,
    approval: DeleteImpactApproval | None = None,
) -> None:
    """Evaluate the impact of deleting the given object.

    Returns ``None`` if the delete is allowed (no blocking impacts and either
    no acknowledgement required or already acknowledged).

    Raises ``HTTPException(409)`` with a ``ModelDependencyConflict`` body if
    the delete is blocked or requires unacknowledged acknowledgement.

    """
    if approval is not None and approval.covers(db, project_id, model_id, (object_type, object_id)):
        return
    loader = ModelDependencyLoader(db)
    snapshot = await loader.load(project_id, model_id)
    graph = build_graph(snapshot)

    target_key = NodeKey(
        tenant_id=str(snapshot.tenant_id),
        project_id=str(snapshot.project_id),
        model_id=str(snapshot.model_id),
        object_type=ObjectType(object_type),
        object_id=str(object_id),
    )

    target_node = graph.node(target_key)
    if target_node is None:
        # Object not in the dependency graph — no dependents, allow.
        return None

    from shared.config.settings import get_settings

    settings = get_settings()
    max_paths = settings.IMPACT_MAX_PATHS_PER_OBJECT
    max_display = settings.IMPACT_MAX_DISPLAY_IMPACTS

    if target_key.object_type == ObjectType.RELATIONSHIP:
        graph = relationship_removal_graph(
            snapshot, graph, target_key, await loader.object_required_tables(graph),
        )
    result = simulate_delete(
        graph, target_key,
        max_paths_per_object=max_paths,
        max_display_impacts=max_display,
    )

    guard = guard_decision(result)
    if guard.decision == "allowed":
        return None

    response = _build_response(
        result, snapshot, str(project_id), str(model_id), graph=graph, guard=guard,
    )

    if guard.blocking_impact_ids:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=ModelDependencyConflict(
                code="MODEL_DEPENDENCY_CONFLICT",
                message_key="impactGuard.blocked",
                dependency_revision=snapshot.dependency_revision,
                impact=response,
            ).model_dump(mode="json"),
        )

    # Soft impacts — check for acknowledgement.
    if guard.acknowledgement_required:
        if response.analysis_id in _acknowledged_analyses(request):
            return None  # Acknowledged, proceed.

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=ModelDependencyConflict(
                code="IMPACT_ACKNOWLEDGEMENT_REQUIRED",
                message_key="impactGuard.acknowledgementRequired",
                dependency_revision=snapshot.dependency_revision,
                impact=response,
            ).model_dump(mode="json"),
        )

    return None


async def evaluate_delete_impacts(
    db,
    tenant_id: str,
    project_id: UUID,
    model_id: UUID,
    targets: Iterable[tuple[str, UUID]],
    request: Optional[Request] = None,
) -> DeleteImpactApproval:
    """Confirm every deletion in one submitted request before any writes.

    Each target is evaluated by the ordinary guard. Keep its own summary so a
    shared dependent is not incorrectly counted as several distinct objects.
    A confirmation never overrides a hard refusal on a later target.
    """
    target_set = frozenset(targets)
    conflicts: list[ModelDependencyConflict] = []
    for object_type, object_id in sorted(target_set):
        try:
            await evaluate_delete_impact(
                db, tenant_id, project_id, model_id, object_type, object_id,
            )
        except HTTPException as exc:
            if exc.status_code != 409 or not isinstance(exc.detail, dict) or exc.detail.get("code") not in (
                "MODEL_DEPENDENCY_CONFLICT", "IMPACT_ACKNOWLEDGEMENT_REQUIRED",
            ):
                raise
            conflicts.append(ModelDependencyConflict.model_validate(exc.detail))
    approval = DeleteImpactApproval(db.sync_session.get_transaction(), project_id, model_id, target_set)
    if not conflicts:
        return approval
    blocked = next((item for item in conflicts if item.code == "MODEL_DEPENDENCY_CONFLICT"), None)
    if blocked is None and all(
        item.impact is not None and item.impact.analysis_id in _acknowledged_analyses(request)
        for item in conflicts
    ):
        return approval
    primary = blocked or conflicts[0]
    primary.additional_impacts = [item.impact for item in conflicts if item is not primary and item.impact is not None]
    raise HTTPException(status_code=409, detail=primary.model_dump(mode="json"))
