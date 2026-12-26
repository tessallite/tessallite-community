"""Composite measures: the typed program behind a measure of type "composite" (Lane 4).

A composite measure is a Measure row in its home model. Its definition is a typed
``composite_measure`` program in ``project_cross_model_recipes`` (the same store,
schema validation, reference checks, dependency guard and publish pinning that shared
calculations already use). The measure points at it with ``semantic_program_id``.

Authoring exchanges the short form ``{operands, combine}``. The operands name a measure
in any model of the project and optionally its fact group; the output and alignment
are fixed here (one computed column named after the measure; alignment is derived per
query from the groups' conformed-dimension bindings).
"""
from __future__ import annotations

import uuid
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select

from shared.auth.project_access import load_scoped_record
from shared.db.models import (
    FactGroup,
    FactGroupTableBinding,
    Measure,
    Model,
    ProjectCrossModelRecipe,
)
from shared.recipes.schema import (
    SemanticProgramSchemaError,
    composite_program_name,
    validate_semantic_program,
)
from shared.schemas.measure_kinds import is_composite
from shared.semantic.kpi_formatter import value_str_if_needed
from shared.semantic.model_validator import _load_model_structure, measure_in_fact_group
from src.api._scope import ensure_ref_in_model


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _uuid_text(value: Any, field: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        raise _unprocessable(f"composite_program {field} must be a UUID") from None


async def _operand_fact_group(db, measure: Measure, model_id: UUID, requested: Any) -> str:
    """The operand measure's fact group: the one named, or the only group holding it."""
    if requested is not None:
        group_id = _uuid_text(requested, "operand fact_group_id")
        group = await load_scoped_record(db, FactGroup, UUID(group_id), model_id=model_id)
        if group is None:
            raise _unprocessable("composite_program operand fact_group_id is not a group of its model")
        return group_id
    structure = await _load_model_structure(model_id, db)
    bindings = (await db.execute(
        select(FactGroupTableBinding.fact_group_id, FactGroupTableBinding.model_table_id)
        .join(FactGroup, FactGroup.id == FactGroupTableBinding.fact_group_id)
        .where(FactGroup.model_id == model_id)
    )).all()
    group_tables = {}
    for group_id, table_id in bindings:
        if table_id in structure.tables:
            group_tables.setdefault(group_id, set()).add(table_id)
    candidates = [
        group_id for group_id, table_ids in group_tables.items()
        if measure_in_fact_group(measure, structure, table_ids)
    ]
    if len(candidates) != 1:
        raise _unprocessable(
            f"measure {measure.name!r} is in {len(candidates)} fact groups; name the operand's fact_group_id"
        )
    return str(candidates[0])


async def build_composite_program(
    db,
    *,
    project_id: UUID,
    measure_name: str,
    composite_program: dict[str, Any],
) -> dict[str, Any]:
    """Validate the short form and return the complete typed program.

    The home is the measure's deployed model. Each operand is later bound and
    executed under its own model/persona by the query router.
    """
    operands_in = composite_program.get("operands")
    combine = composite_program.get("combine")
    if not isinstance(operands_in, list) or not operands_in:
        raise _unprocessable("composite_program operands must be a non-empty list")
    operands: list[dict[str, Any]] = []
    for index, raw in enumerate(operands_in):
        if not isinstance(raw, dict):
            raise _unprocessable(f"composite_program operand {index} must be an object")
        operand_id = _uuid_text(raw.get("id"), "operand id")
        model_id = UUID(_uuid_text(raw.get("model_id"), "operand model_id"))
        model = await load_scoped_record(db, Model, model_id, project_id=project_id)
        if model is None:
            raise _unprocessable("composite_program operand model_id must be a model in this project")
        measure = await ensure_ref_in_model(
            db, Measure, ref_id=UUID(_uuid_text(raw.get("measure_id"), "operand measure_id")),
            model_id=model_id, project_id=project_id,
            field_name="composite_program.operands.measure_id",
            noun="a measure in the operand's model", required=True,
        )
        if is_composite(measure):
            raise _unprocessable("a composite measure cannot use another composite measure as an operand")
        operands.append({
            "id": operand_id,
            "name": f"operand_{index + 1}",
            "model_id": str(model_id),
            "fact_group_id": await _operand_fact_group(db, measure, model_id, raw.get("fact_group_id")),
            "measure_ids": [str(measure.id)],
            "dimension_bindings": [],
        })
    program = {
        "kind": "composite_measure",
        "operands": operands,
        "combine": combine,
        "output": {
            "shape": "measure",
            "columns": [{"name": measure_name, "data_type": "numeric", "source": None}],
            "alignment": [],
        },
    }
    try:
        validate_semantic_program(program)
    except SemanticProgramSchemaError as exc:
        raise _unprocessable(f"composite_program is invalid: {exc}") from exc
    return program


def _combine_for_editor(node: Any) -> Any:
    if not isinstance(node, dict):
        return node
    if type(node.get("const")) is int:
        exact = value_str_if_needed(node["const"])
        if exact is not None:
            return {**node, "const": exact}
    if isinstance(node.get("args"), list):
        return {**node, "args": [_combine_for_editor(child) for child in node["args"]]}
    return node


def composite_program_view(program: dict[str, Any] | None) -> dict[str, Any] | None:
    """The short form returned to editors and clients."""
    if not isinstance(program, dict):
        return None
    return {
        "operands": [
            {
                "id": operand.get("id"),
                "model_id": operand.get("model_id"),
                "fact_group_id": operand.get("fact_group_id"),
                "measure_id": (operand.get("measure_ids") or [None])[0],
            }
            for operand in program.get("operands") or []
            if isinstance(operand, dict)
        ],
        "combine": _combine_for_editor(program.get("combine")),
    }


async def save_program(
    db, *, project_id: UUID, model: Model, measure_name: str, description: str | None,
    program: dict[str, Any], existing_id: UUID | None = None,
) -> ProjectCrossModelRecipe:
    """Create or update the program row behind one composite measure."""
    row = await load_scoped_record(db, ProjectCrossModelRecipe, existing_id, project_id=project_id) if existing_id else None
    if row is None:
        row = ProjectCrossModelRecipe(
            project_id=project_id, parameters=[], steps=[],
            name=composite_program_name(model.slug, measure_name),
        )
        db.add(row)
    row.name = composite_program_name(model.slug, measure_name)
    row.description = description
    row.semantic_program = program
    await db.flush()
    return row
