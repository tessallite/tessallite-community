"""Validation and resolution of a selected semantic program against the deployed snapshots of its models (Bug-10470: split out of ``snapshot_resolver``)."""
from __future__ import annotations

from src.semantic import conformed_binding as _conformed_binding
from src.semantic import fact_group_membership as _fact_group_membership

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Model
from shared.recipes.schema import SemanticProgramSchemaError
from shared.recipes.schema import validate_semantic_program
from src.composition.semantic_expression import NumericExpressionError
from src.composition.semantic_expression import validate_numeric_expression
from src.ir.logical_query import DeployedSnapshotUnavailableError


async def project_operand_model(db: AsyncSession, model_id: Any, project_id: Any) -> Model | None:
    """An operand's model, read only inside the home model's project.

    The project is part of the lookup, so a model of another project and an
    unknown id are the same answer, ``None``, and nothing of the other model
    is read.
    """
    try:
        model_uuid = uuid.UUID(str(model_id))
        project_uuid = uuid.UUID(str(project_id))
    except (ValueError, TypeError, AttributeError):
        return None
    result = await db.execute(
        select(Model).where(Model.id == model_uuid, Model.project_id == project_uuid)
    )
    return result.scalar_one_or_none()


def _validate_row_aligned_snapshot_bindings(
    *,
    shape: snapshot_resolver.DeployedShape,
    model_id: str,
    fact_group_id: str,
    operand: dict[str, Any],
    output_alignment: list[dict[str, Any]],
    model_label: Any,
) -> None:
    """Prove row-aligned binding metadata belongs to one deployed snapshot."""
    bindings = operand.get("dimension_bindings")
    if not isinstance(bindings, list):
        raise _fact_group_membership._composed_refusal(model_label, "operand dimension_bindings must be a list")
    alignment_specs = {
        (
            _fact_group_membership._canonical_program_uuid(
                item.get("conformed_dimension_id"),
                model_label=model_label,
                field=f"output alignment {index} conformed_dimension_id",
            ),
            item.get("grain_rank"),
        )
        for index, item in enumerate(output_alignment)
        if isinstance(item, dict)
    }
    seen_specs: set[tuple[str, Any]] = set()
    seen_bindings: set[str] = set()
    for index, declaration in enumerate(bindings):
        if not isinstance(declaration, dict):
            raise _fact_group_membership._composed_refusal(
                model_label, f"operand dimension binding {index} is malformed"
            )
        conformed_id = _fact_group_membership._canonical_program_uuid(
            declaration.get("conformed_dimension_id"),
            model_label=model_label,
            field=f"operand dimension binding {index} conformed_dimension_id",
        )
        binding_id = _fact_group_membership._canonical_program_uuid(
            declaration.get("binding_id"),
            model_label=model_label,
            field=f"operand dimension binding {index} binding_id",
        )
        grain_rank = declaration.get("grain_rank")
        spec = (conformed_id, grain_rank)
        if spec in seen_specs or binding_id in seen_bindings:
            raise _fact_group_membership._composed_refusal(
                model_label,
                f"operand dimension binding {index} is duplicated",
            )
        seen_specs.add(spec)
        seen_bindings.add(binding_id)
        if not isinstance(grain_rank, int) or isinstance(grain_rank, bool) or grain_rank < 0:
            raise _fact_group_membership._composed_refusal(
                model_label,
                f"operand dimension binding {index} has invalid stable identity",
            )
        if (conformed_id, grain_rank) not in alignment_specs:
            # A binding outside the requested output is not an alignment key for
            # this exact-grain slice and cannot silently influence its child SQL.
            raise _fact_group_membership._composed_refusal(
                model_label,
                f"operand dimension binding {binding_id} is outside output alignment",
            )
        _conformed_binding.resolve_conformed_binding(
            shape=shape,
            model_id=model_id,
            fact_group_id=fact_group_id,
            conformed_dimension_id=conformed_id,
            binding_id=binding_id,
            grain_rank=grain_rank,
            model_label=model_label,
        )


def _validate_row_aligned_coverage(
    *,
    program: dict[str, Any],
    operand_specs: list[set[tuple[str, int]]],
    model_label: Any,
) -> None:
    output = program.get("output") or {}
    alignment = output.get("alignment") if isinstance(output, dict) else None
    if not isinstance(alignment, list) or not alignment:
        raise _fact_group_membership._composed_refusal(model_label, "row-aligned output requires a non-empty alignment")
    requested = {
        (
            _fact_group_membership._canonical_program_uuid(
                item.get("conformed_dimension_id"),
                model_label=model_label,
                field="output alignment conformed_dimension_id",
            ),
            item.get("grain_rank"),
        )
        for item in alignment if isinstance(item, dict)
    }
    if any(spec not in requested for specs in operand_specs for spec in specs):
        raise _fact_group_membership._composed_refusal(model_label, "row-aligned operand alignment is malformed")
    covered_by_one_operand = any(
        requested.issubset(specs) for specs in operand_specs
    )
    if not covered_by_one_operand:
        raise _fact_group_membership._composed_refusal(
            model_label, "no operand establishes the complete requested exact grain"
        )


def _validate_scalar_composite_shape(
    *,
    model_id: str,
    model_label: Any,
    program: dict[str, Any],
) -> None:
    """Apply the supported one-column composite shape gate after schema validation."""
    kind = program.get("kind")
    if kind not in {"composite_measure", "table_program"}:
        raise _fact_group_membership._composed_refusal(
            model_label,
            "only kind=composite_measure or table_program is supported by the "
            "Phase 3 composer",
        )
    output = program.get("output")
    if not isinstance(output, dict):
        raise _fact_group_membership._composed_refusal(
            model_label,
            "the selected output declaration is malformed",
        )
    shape = output.get("shape")
    if kind == "composite_measure" and shape not in {"scalar", "measure"}:
        raise _fact_group_membership._composed_refusal(
            model_label,
            "composite_measure supports only output.shape=scalar or measure",
        )
    if kind == "table_program" and shape != "row_aligned":
        raise _fact_group_membership._composed_refusal(
            model_label,
            "table_program supports only output.shape=row_aligned",
        )
    operands = program.get("operands")
    valid_operand_count = (
        isinstance(operands, list)
        and (bool(operands) if shape in {"measure", "row_aligned"} else len(operands) == 2)
    )
    if not valid_operand_count:
        raise _fact_group_membership._composed_refusal(
            model_label,
            (
                "the composer requires at least one declared operand"
                if shape in {"measure", "row_aligned"}
                else "the scalar composer requires exactly two declared operands"
            ),
        )
    output_columns = output.get("columns")
    if not isinstance(output_columns, list) or not output_columns:
        raise _fact_group_membership._composed_refusal(
            model_label,
            "the selected output declaration must contain at least one column",
        )
    if shape != "row_aligned" and len(output_columns) != 1:
        raise _fact_group_membership._composed_refusal(
            model_label,
            "the composite-measure composer requires exactly one output column",
        )
    if shape == "row_aligned" and not output.get("alignment"):
        raise _fact_group_membership._composed_refusal(
            model_label,
            "row-aligned output requires a non-empty alignment",
        )
    if shape != "row_aligned" and output.get("alignment"):
        raise _fact_group_membership._composed_refusal(
            model_label,
            "alignment dimensions are supported only by row-aligned output",
        )
    for operand in operands:
        if not isinstance(operand, dict):
            # The shared schema validator normally catches this first. Keep the
            # guard explicit so this function remains fail-closed if the shared
            # schema ever becomes less strict.
            raise _fact_group_membership._composed_refusal(model_label, "an operand declaration is malformed")
        if len(operand.get("measure_ids") or []) != 1:
            raise _fact_group_membership._composed_refusal(
                model_label,
                "each composite operand must declare exactly one measure",
            )
        if kind == "composite_measure" and operand.get("dimension_bindings"):
            raise _fact_group_membership._composed_refusal(
                model_label,
                "alignment dimension bindings are not supported by the "
                "composite-measure composer",
            )
        if kind == "table_program" and not isinstance(
            operand.get("dimension_bindings", []), list
        ):
            raise _fact_group_membership._composed_refusal(
                model_label,
                "row-aligned operand dimension_bindings must be a list",
            )
    combine = program.get("combine")
    try:
        validate_numeric_expression(combine)
    except NumericExpressionError as exc:
        raise _fact_group_membership._composed_refusal(
            model_label,
            str(exc),
        ) from exc

    selected_model_id = _fact_group_membership._canonical_program_uuid(
        model_id,
        model_label=model_label,
        field="selected model id",
    )
    operand_model_ids = {
        _fact_group_membership._canonical_program_uuid(
            operand.get("model_id"),
            model_label=model_label,
            field="operand model id",
        )
        for operand in operands
        if isinstance(operand, dict)
    }
    if selected_model_id not in operand_model_ids:
        raise _fact_group_membership._composed_refusal(
            model_label,
            "the selected program has no operand in the requested model scope",
        )


async def _validate_semantic_program_snapshot_scope(
    *,
    selected_model: Any,
    model_label: str,
    selected_shape: snapshot_resolver.DeployedShape,
    program: dict[str, Any],
    db: AsyncSession,
    expected_deployments: Any = None,
) -> None:
    """Verify operand IDs against each operand model's deployed snapshot.

    The schema walker proves that references are UUID-shaped and internally
    consistent. This second, serving-only check proves that those IDs belong to
    the immutable deployed model snapshots participating in the selection. It
    intentionally does not query ProjectCrossModelRecipe or live measure rows.
    """
    selected_model_id = _fact_group_membership._canonical_program_uuid(
        getattr(selected_model, "id", None),
        model_label=model_label,
        field="selected model id",
    )
    selected_project_id = getattr(selected_model, "project_id", None)
    expected = _fact_group_membership._expected_deployment_map(
        expected_deployments,
        model_label=model_label,
    )
    _fact_group_membership._assert_expected_deployment(
        selected_model,
        expected,
        model_label=model_label,
    )
    if expected is not None:
        expected_model_ids = set(expected)
        actual_model_ids = {
            _fact_group_membership._binding_model_key(operand.get("model_id"))
            for operand in program.get("operands", [])
            if isinstance(operand, dict)
        }
        if expected_model_ids != actual_model_ids:
            missing = sorted(actual_model_ids - expected_model_ids)
            extra = sorted(expected_model_ids - actual_model_ids)
            detail = "expected deployment bindings do not match program operands"
            if missing:
                detail += f"; missing={missing}"
            if extra:
                detail += f"; extra={extra}"
            raise _fact_group_membership._composed_refusal(model_label, detail)
    output = program.get("output") or {}
    output_shape = output.get("shape") if isinstance(output, dict) else None
    output_alignment = (
        output.get("alignment") if isinstance(output, dict) else None
    )
    operand_alignment_specs: list[set[tuple[str, int]]] = []
    for operand in program["operands"]:
        operand_model_id = _fact_group_membership._canonical_program_uuid(
            operand.get("model_id"),
            model_label=model_label,
            field="operand model id",
        )
        if operand_model_id == selected_model_id:
            operand_model = selected_model
            operand_shape = selected_shape
        else:
            # One refusal for an unknown model and for a model of another
            # project: the project is part of the lookup (Bug-14129).
            operand_model = await project_operand_model(db, operand_model_id, selected_project_id)
            if operand_model is None:
                raise _fact_group_membership._composed_refusal(
                    model_label,
                    "a model this calculation reads is not a model of this project",
                )
            _fact_group_membership._assert_expected_deployment(
                operand_model,
                expected,
                model_label=model_label,
            )
            if getattr(operand_model, "deployed_version_id", None) is None:
                raise _fact_group_membership._composed_refusal(
                    model_label,
                    f"operand model {operand_model_id} has no deployed snapshot",
                )
            operand_shape = await snapshot_resolver.resolve_deployed_shape(operand_model, db)
            if operand_shape is None:
                # Bug-10469: name the home model, like every other composite
                # refusal; the operand's model may be one the caller cannot see.
                raise DeployedSnapshotUnavailableError(
                    f'Model "{model_label}": a composite measure operand\'s '
                    "deployed snapshot is unavailable or corrupt."
                )

        fact_group_id = _fact_group_membership._canonical_program_uuid(
            operand.get("fact_group_id"),
            model_label=model_label,
            field="operand fact-group id",
        )
        fact_group_ids = {
            _fact_group_membership._canonical_snapshot_uuid(
                group.get("id"),
                model_label=model_label,
                field="deployed fact-group id",
            )
            for group in operand_shape.fact_groups
            if isinstance(group, dict)
        }
        if fact_group_id not in fact_group_ids:
            raise _fact_group_membership._composed_refusal(
                model_label,
                f"operand fact group {fact_group_id} is not in its deployed snapshot",
            )
        measure_id = _fact_group_membership._canonical_program_uuid(
            operand.get("measure_ids", [None])[0],
            model_label=model_label,
            field="operand measure id",
        )
        measure_ids = {
            _fact_group_membership._canonical_snapshot_uuid(
                getattr(candidate, "id", None),
                model_label=model_label,
                field="deployed measure id",
            )
            for candidate in operand_shape.measures
        }
        if measure_id not in measure_ids:
            raise _fact_group_membership._composed_refusal(
                model_label,
                f"operand measure {measure_id} is not in its deployed snapshot",
            )
        measure = next(
            (
                candidate
                for candidate in operand_shape.measures
                if _fact_group_membership._canonical_snapshot_uuid(
                    getattr(candidate, "id", None),
                    model_label=model_label,
                    field="deployed measure id",
                ) == measure_id
            ),
            None,
        )
        if not _fact_group_membership.measure_belongs_to_fact_group(
            operand_shape,
            measure,
            fact_group_id,
            model_label=model_label,
            allow_parent_alias_lineage=True,
        ):
            raise _fact_group_membership._composed_refusal(
                model_label,
                f"operand measure {measure_id} is outside fact group {fact_group_id}",
            )
        if output_shape == "row_aligned":
            _validate_row_aligned_snapshot_bindings(
                shape=operand_shape,
                model_id=operand_model_id,
                fact_group_id=fact_group_id,
                operand=operand,
                output_alignment=output_alignment
                if isinstance(output_alignment, list)
                else [],
                model_label=model_label,
            )
            operand_alignment_specs.append({
                (
                    _fact_group_membership._canonical_program_uuid(
                        binding.get("conformed_dimension_id"),
                        model_label=model_label,
                        field="operand dimension binding conformed_dimension_id",
                    ),
                    binding.get("grain_rank"),
                )
                for binding in (operand.get("dimension_bindings") or [])
                if isinstance(binding, dict)
            })
    if output_shape == "row_aligned":
        _validate_row_aligned_coverage(
            program=program,
            operand_specs=operand_alignment_specs,
            model_label=model_label,
        )


async def resolve_selected_semantic_program(
    model_id: Any,
    db: AsyncSession,
    semantic_program_id: Any,
    expected_deployments: Any = None,
) -> snapshot_resolver.SelectedSemanticProgram:
    """Resolve one selected program strictly from the deployed snapshot.

    ``semantic_program_id`` is the only request-side selector. Raw program JSON
    and live recipe rows are intentionally not accepted here. Every failure is
    a typed composed-query refusal (apart from an unavailable deployed snapshot,
    which retains the existing typed 503 boundary).
    """
    # Tenant ORM models use UUID primary keys in production. Preserve the
    # existing router's string-ID test/double contract for non-UUID internal
    # callers while normalising real UUIDs before the ORM lookup.
    try:
        model_lookup_id = uuid.UUID(str(model_id))
    except (ValueError, TypeError, AttributeError):
        model_lookup_id = model_id
    model = await db.get(Model, model_lookup_id)
    model_label = str(getattr(model, "display_name", None) or model_lookup_id)
    if model is None or getattr(model, "deployed_version_id", None) is None:
        raise _fact_group_membership._composed_refusal(model_label, "the requested model has no deployed snapshot")
    shape = await snapshot_resolver.resolve_deployed_shape(model, db)
    if shape is None:
        raise DeployedSnapshotUnavailableError(
            f'Model "{model_label}" is deployed but its deployed snapshot is '
            "unavailable or corrupt."
        )
    try:
        requested_id = uuid.UUID(str(semantic_program_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise _fact_group_membership._composed_refusal(
            model_label,
            "semantic_program_id must be a stable UUID selector",
        ) from exc
    requested_id_text = str(requested_id)

    matches: list[dict[str, Any]] = []
    for row in shape.semantic_programs:
        if not isinstance(row, dict):
            raise _fact_group_membership._composed_refusal(model_label, "a pinned shared-calculation entry is malformed")
        row_id = row.get("id")
        try:
            row_id_text = str(uuid.UUID(str(row_id)))
        except (ValueError, TypeError, AttributeError):
            if str(row_id) == requested_id_text:
                raise _fact_group_membership._composed_refusal(
                    model_label,
                    "the selected pinned shared-calculation entry has an invalid id",
                )
            continue
        if row_id_text == requested_id_text:
            matches.append(row)
    if not matches:
        raise _fact_group_membership._composed_refusal(
            model_label,
            f"semantic_program_id {requested_id_text} is not present in the deployed snapshot",
        )
    if len(matches) != 1:
        raise _fact_group_membership._composed_refusal(
            model_label,
            f"semantic_program_id {requested_id_text} is duplicated in the deployed snapshot",
        )

    declaration = matches[0]
    program = declaration.get("semantic_program")
    try:
        validate_semantic_program(program)
    except SemanticProgramSchemaError as exc:
        raise _fact_group_membership._composed_refusal(
            model_label,
            f"the selected pinned shared-calculation entry is malformed ({exc})",
        ) from exc
    if not isinstance(program, dict):
        # The shared validator currently raises for this case; retain an
        # explicit guard for static/type-checking and future validator changes.
        raise _fact_group_membership._composed_refusal(model_label, "the selected shared-calculation payload is malformed")
    _validate_scalar_composite_shape(
        model_id=str(model.id),
        model_label=model_label,
        program=program,
    )
    await _validate_semantic_program_snapshot_scope(
        selected_model=model,
        model_label=model_label,
        selected_shape=shape,
        program=program,
        db=db,
        expected_deployments=expected_deployments,
    )
    return snapshot_resolver.SelectedSemanticProgram(
        model=model,
        shape=shape,
        declaration=declaration,
        semantic_program=program,
    )


# Deployed snapshot acquisition stays at its request-pinning owner.
from src.semantic import snapshot_resolver
