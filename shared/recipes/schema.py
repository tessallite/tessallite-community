"""Canonical schema walker for cross-model recipe combine expressions."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from shared.db.models import Measure
    from shared.semantic.model_validator import _ModelStructure


COMBINE_OP_ARITY: dict[str, tuple[int, int | None]] = {
    **{
        name: (2, 2)
        for name in (
            "add", "sub", "mul", "div", "floordiv", "mod", "pow",
            "eq", "ne", "lt", "le", "gt", "ge",
        )
    },
    "not": (1, 1),
    "neg": (1, 1),
    "abs": (1, 1),
    "len": (1, 1),
    "round": (1, 2),
    "min": (1, None),
    "max": (1, None),
    "sum": (1, None),
    "and": (2, None),
    "or": (2, None),
    "if": (3, 3),
}


@dataclass(frozen=True)
class CombineReference:
    step: str
    measure: str
    path: str
    container: dict[str, Any] = field(compare=False, repr=False)
    # Semantic-program references use stable operand/measure UUIDs rather than
    # the legacy agent recipe's step/measure names.  Keep the legacy fields so
    # existing recipe validation and callers remain source-compatible.
    operand_id: str | None = None
    measure_id: str | None = None


@dataclass(frozen=True)
class CombineSchemaIssue:
    path: str
    detail: str
    scope: Any = field(compare=False, repr=False)


class CombineSchemaError(ValueError):
    def __init__(self, path: str, detail: str):
        self.path = path
        self.detail = detail
        super().__init__(f"{path}: {detail}")


def collect_combine_references(
    node: Any,
    *,
    path: str = "$.combine",
    reference_mode: str = "either",
) -> list[CombineReference]:
    """Validate the complete expression tree and return its typed references."""
    references, issues = inspect_combine_tree(
        node, path=path, reference_mode=reference_mode
    )
    if issues:
        first = issues[0]
        raise CombineSchemaError(first.path, first.detail)
    return references


def inspect_combine_tree(
    node: Any,
    *,
    path: str = "$.combine",
    reference_mode: str = "either",
) -> tuple[list[CombineReference], list[CombineSchemaIssue]]:
    """Walk every reachable branch, retaining exact paths for schema defects."""
    if reference_mode not in {"either", "legacy", "semantic"}:
        raise ValueError(f"unsupported reference mode: {reference_mode!r}")
    if not isinstance(node, dict):
        return [], [CombineSchemaIssue(path, "must be an object", node)]
    kinds = {"const", "ref", "op"} & set(node)
    if len(kinds) != 1:
        return [], [CombineSchemaIssue(
            path, "must have exactly one of 'const', 'ref', or 'op'", node
        )]
    if "const" in node:
        if not isinstance(node["const"], (int, float, str, bool)):
            return [], [CombineSchemaIssue(
                f"{path}.const",
                "must be a number, string, or boolean",
                node["const"],
            )]
        return [], []
    if "ref" in node:
        ref = node["ref"]
        if not isinstance(ref, dict):
            return [], [CombineSchemaIssue(
                f"{path}.ref",
                "must be an object with step/measure or operand_id/measure_id",
                ref,
            )]
        has_legacy = "step" in ref or "measure" in ref
        has_semantic = "operand_id" in ref or "measure_id" in ref
        if has_legacy and has_semantic:
            return [], [CombineSchemaIssue(
                f"{path}.ref", "must use one reference form, not both", ref
            )]
        if has_semantic:
            if reference_mode == "legacy":
                return [], [CombineSchemaIssue(
                    f"{path}.ref", "must use legacy step/measure references", ref
                )]
            operand_id = ref.get("operand_id")
            measure_id = ref.get("measure_id")
            if not isinstance(operand_id, str) or not operand_id:
                return [], [CombineSchemaIssue(
                    f"{path}.ref.operand_id",
                    "must be a non-empty string",
                    ref,
                )]
            if not isinstance(measure_id, str) or not measure_id:
                return [], [CombineSchemaIssue(
                    f"{path}.ref.measure_id",
                    "must be a non-empty string",
                    ref,
                )]
            return [CombineReference(
                "", "", f"{path}.ref", ref,
                operand_id=operand_id,
                measure_id=measure_id,
            )], []
        if reference_mode == "semantic":
            return [], [CombineSchemaIssue(
                f"{path}.ref",
                "must use operand_id/measure_id references",
                ref,
            )]
        step = ref.get("step")
        measure = ref.get("measure")
        if not isinstance(step, str) or not step:
            return [], [CombineSchemaIssue(
                f"{path}.ref.step", "must be a non-empty string", ref
            )]
        if not isinstance(measure, str) or not measure:
            return [], [CombineSchemaIssue(
                f"{path}.ref.measure", "must be a non-empty string", ref
            )]
        return [CombineReference(step, measure, f"{path}.ref", ref)], []

    op = node["op"]
    if not isinstance(op, str) or not op:
        return [], [CombineSchemaIssue(
            f"{path}.op", "must be a non-empty string", node
        )]
    if op not in COMBINE_OP_ARITY:
        return [], [CombineSchemaIssue(
            f"{path}.op", f"unsupported operator {op!r}", node
        )]
    args = node.get("args")
    if not isinstance(args, list):
        return [], [CombineSchemaIssue(f"{path}.args", "must be a list", args)]
    minimum, maximum = COMBINE_OP_ARITY[op]
    if len(args) < minimum or (maximum is not None and len(args) > maximum):
        return [], [CombineSchemaIssue(
            f"{path}.args", f"invalid arity {len(args)} for operator {op!r}", args
        )]
    references: list[CombineReference] = []
    issues: list[CombineSchemaIssue] = []
    for index, child in enumerate(args):
        child_references, child_issues = inspect_combine_tree(
            child,
            path=f"{path}.args[{index}]",
            reference_mode=reference_mode,
        )
        references.extend(child_references)
        issues.extend(child_issues)
    return references, issues


SEMANTIC_PROGRAM_KINDS = {
    "composite_measure",
    "table_program",
}
SEMANTIC_PROGRAM_OUTPUT_SHAPES = {
    "scalar",
    "measure",
    "row_aligned",
}


@dataclass(frozen=True)
class SemanticProgramSchemaIssue:
    path: str
    detail: str
    scope: Any = field(compare=False, repr=False)


class SemanticProgramSchemaError(ValueError):
    def __init__(self, path: str, detail: str):
        self.path = path
        self.detail = detail
        super().__init__(f"{path}: {detail}")


class SemanticProgramReferenceError(ValueError):
    """A typed declaration cannot be resolved in its project/model scope."""

    def __init__(self, detail: str, *, code: str = "reference"):
        self.code = code
        super().__init__(detail)


def program_operand_model_ids(program: Any) -> set[str]:
    """The models a shared calculation computes from: its operands' models.

    A shared calculation that is not a composite measure belongs to each of
    these models: it is pinned in their saved versions and listed in their
    Model Health.
    """
    operands = program.get("operands", []) if isinstance(program, dict) else []
    if not isinstance(operands, (list, tuple)):
        return set()
    return {
        str(operand.get("model_id"))
        for operand in operands
        if isinstance(operand, dict) and operand.get("model_id")
    }


def composite_program_name(model_slug: str, measure_name: str) -> str:
    """Project-unique name of a composite measure's program row."""
    return f"composite:{model_slug}.{measure_name}"


def published_composite_program(
    declarations: list[dict[str, Any]], *, program_id: Any, measure_id: Any,
) -> dict[str, Any]:
    """Follow the measure's FK within its home snapshot, including older publications."""
    matches = [
        row for row in declarations
        if isinstance(row, dict) and str(row.get("id")) == str(program_id)
    ]
    if len(matches) != 1:
        raise SemanticProgramReferenceError("composite home definition is unavailable")
    row = matches[0]
    home = row.get("home_measure_id")
    program = row.get("semantic_program")
    if ((home is not None and str(home) != str(measure_id))
            or not isinstance(program, dict) or program.get("kind") != "composite_measure"):
        raise SemanticProgramReferenceError("composite home definition is invalid")
    return program


async def resolve_semantic_program_references(
    db,
    project_id: UUID,
    program: dict[str, Any],
    *,
    structures: dict[UUID, _ModelStructure | None] | None = None,
) -> list[Measure]:
    """Resolve all typed declaration references against authoritative rows.

    The shape walker above is intentionally database-free.  This small shared
    resolver is the one live-row authority used by agent recipe CRUD and the
    immutable model snapshot Save boundary; callers map its domain error to
    their own transport response. Returns the resolved operand measures for
    callers that also validate their definitions.
    """
    from sqlalchemy import select

    from shared.db.models import (
        ConformedDimension,
        FactGroup,
        FactGroupDimensionBinding,
        FactGroupTableBinding,
        Measure,
        Model,
        ModelTable,
    )

    operands = program["operands"]
    model_ids = [UUID(str(operand["model_id"])) for operand in operands]
    fact_group_ids = [UUID(str(operand["fact_group_id"])) for operand in operands]
    measure_ids = [
        UUID(str(measure_id))
        for operand in operands
        for measure_id in operand["measure_ids"]
    ]
    binding_ids = [
        UUID(str(binding["binding_id"]))
        for operand in operands
        for binding in operand.get("dimension_bindings", [])
    ]
    conformed_ids = [
        UUID(str(binding["conformed_dimension_id"]))
        for operand in operands
        for binding in operand.get("dimension_bindings", [])
    ]
    declared_alignment = {
        (
            str(binding["conformed_dimension_id"]),
            binding["grain_rank"],
        )
        for operand in operands
        for binding in operand.get("dimension_bindings", [])
    }
    for alignment in program["output"].get("alignment", []):
        if (
            str(alignment["conformed_dimension_id"]),
            alignment["grain_rank"],
        ) not in declared_alignment:
            raise SemanticProgramReferenceError(
                "semantic_program output alignment must reference an "
                "operand's explicit conformed binding and grain",
                code="alignment",
            )

    model_rows = list(
        (
            await db.execute(
                select(Model).where(
                    Model.id.in_(set(model_ids)),
                    Model.project_id == project_id,
                )
            )
        ).scalars().all()
    )
    models = {row.id: row for row in model_rows}
    if set(models) != set(model_ids):
        missing = sorted(str(model_id) for model_id in set(model_ids) - set(models))
        raise SemanticProgramReferenceError(
            "semantic_program model references are outside project scope: "
            + ", ".join(missing),
            code="model_scope",
        )

    fact_group_rows = list(
        (
            await db.execute(
                select(FactGroup).where(
                    FactGroup.id.in_(set(fact_group_ids)),
                    FactGroup.model_id.in_(set(model_ids)),
                )
            )
        ).scalars().all()
    )
    fact_groups = {row.id: row for row in fact_group_rows}
    if set(fact_groups) != set(fact_group_ids):
        raise SemanticProgramReferenceError(
            "semantic_program fact_group references are missing or cross-model",
            code="fact_group_scope",
        )
    for operand in operands:
        operand_model_id = UUID(str(operand["model_id"]))
        fact_group_id = UUID(str(operand["fact_group_id"]))
        if fact_groups[fact_group_id].model_id != operand_model_id:
            raise SemanticProgramReferenceError(
                f"semantic_program operand {operand['id']} fact_group_id "
                "does not belong to its model_id",
                code="fact_group_scope",
            )

    group_table_rows = list(
        (
            await db.execute(
                select(FactGroupTableBinding, ModelTable)
                .join(ModelTable, ModelTable.id == FactGroupTableBinding.model_table_id)
                .where(
                    FactGroupTableBinding.fact_group_id.in_(set(fact_group_ids)),
                    ModelTable.model_id.in_(set(model_ids)),
                )
            )
        ).all()
    )
    group_table_ids: dict[UUID, set[UUID]] = {
        group_id: set() for group_id in fact_group_ids
    }
    for binding, table in group_table_rows:
        if fact_groups[binding.fact_group_id].model_id != table.model_id:
            raise SemanticProgramReferenceError(
                "semantic_program FactGroup binding crosses model scope",
                code="fact_group_scope",
            )
        if table.alias_of_table_id is not None:
            canonical = (
                await db.execute(
                    select(ModelTable).where(
                        ModelTable.id == table.alias_of_table_id,
                        ModelTable.model_id == table.model_id,
                        ModelTable.alias_of_table_id.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if canonical is None:
                raise SemanticProgramReferenceError(
                    "semantic_program FactGroup binding contains an invalid table alias",
                    code="fact_group_scope",
                )
        group_table_ids[binding.fact_group_id].add(table.id)

    measure_rows = list(
        (
            await db.execute(
                select(Measure).where(
                    Measure.id.in_(set(measure_ids)),
                    Measure.model_id.in_(set(model_ids)),
                )
            )
        ).scalars().all()
    )
    measures = {row.id: row for row in measure_rows}
    if set(measures) != set(measure_ids):
        raise SemanticProgramReferenceError(
            "semantic_program measure references are missing or cross-model",
            code="measure_scope",
        )
    from shared.semantic.model_validator import _load_model_structure, measure_in_fact_group

    structures = structures if structures is not None else {}
    for operand in operands:
        operand_model_id = UUID(str(operand["model_id"]))
        fact_group_id = UUID(str(operand["fact_group_id"]))
        structure = structures.get(operand_model_id)
        if structure is None:
            structure = structures[operand_model_id] = await _load_model_structure(operand_model_id, db)
        for measure_id_text in operand["measure_ids"]:
            measure = measures[UUID(str(measure_id_text))]
            if measure.model_id != operand_model_id or not measure_in_fact_group(
                measure, structure, group_table_ids[fact_group_id],
            ):
                raise SemanticProgramReferenceError(
                    f"semantic_program operand {operand['id']} measure does not "
                    "belong to its model and FactGroup tables",
                    code="measure_outside_fact_group",
                )

    if conformed_ids:
        conformed_rows = list(
            (
                await db.execute(
                    select(ConformedDimension).where(
                        ConformedDimension.id.in_(set(conformed_ids)),
                        ConformedDimension.project_id == project_id,
                    )
                )
            ).scalars().all()
        )
        if {row.id for row in conformed_rows} != set(conformed_ids):
            raise SemanticProgramReferenceError(
                "semantic_program conformed dimension references are "
                "outside project scope",
                code="conformed_scope",
            )

    if binding_ids:
        binding_rows = list(
            (
                await db.execute(
                    select(FactGroupDimensionBinding).where(
                        FactGroupDimensionBinding.id.in_(set(binding_ids)),
                        FactGroupDimensionBinding.model_id.in_(set(model_ids)),
                        FactGroupDimensionBinding.fact_group_id.in_(set(fact_group_ids)),
                        FactGroupDimensionBinding.conformed_dimension_id.in_(
                            set(conformed_ids)
                        ),
                    )
                )
            ).scalars().all()
        )
        bindings = {row.id: row for row in binding_rows}
        if set(bindings) != set(binding_ids):
            raise SemanticProgramReferenceError(
                "semantic_program dimension binding references are missing "
                "or cross-scope",
                code="binding_scope",
            )
        # The pinned scope and the structure come from the rule serving applies.
        from shared.semantic.model_validator import conformed_binding_problem

        shapes: dict[UUID, Any] = {}
        for operand in operands:
            operand_model_id = UUID(str(operand["model_id"]))
            for declaration in operand.get("dimension_bindings", []):
                if operand_model_id not in shapes:
                    shapes[operand_model_id] = await _live_binding_shape(db, operand_model_id)
                if reason := conformed_binding_problem(
                    shapes[operand_model_id], operand, declaration,
                ):
                    raise SemanticProgramReferenceError(
                        f"semantic_program operand {operand['id']}: {reason}",
                        code="binding_structure",
                    )

    return measure_rows


async def _live_binding_shape(db, model_id: UUID) -> Any:
    """Read the rows the binding rule needs, as a saved snapshot would hold them."""
    from sqlalchemy import select

    from shared.db.models import (
        ConformedDimension,
        Dimension,
        FactGroup,
        FactGroupDimensionBinding,
        FactGroupTableBinding,
        HierarchyDefinition,
        HierarchyLevel,
        ModelColumn,
        ModelTable,
    )
    from shared.model_snapshot.serialiser import SNAPSHOT_SCHEMA_VERSION
    from shared.model_snapshot.serialiser import row_to_snapshot_dict as row
    from shared.semantic.conformed_binding import snapshot_binding_shape

    async def rows(statement) -> list[Any]:
        return list((await db.execute(statement)).scalars().all())

    tables = await rows(select(ModelTable).where(ModelTable.model_id == model_id))
    columns = await rows(
        select(ModelColumn).where(ModelColumn.model_table_id.in_([t.id for t in tables]))
    ) if tables else []
    hierarchies = []
    for hierarchy in await rows(
        select(HierarchyDefinition).where(HierarchyDefinition.model_id == model_id)
    ):
        levels = await rows(
            select(HierarchyLevel).where(HierarchyLevel.hierarchy_id == hierarchy.id)
        )
        hierarchies.append({**row(hierarchy), "levels": [row(level) for level in levels]})
    groups = []
    for group in await rows(select(FactGroup).where(FactGroup.model_id == model_id)):
        bindings = await rows(
            select(FactGroupTableBinding).where(FactGroupTableBinding.fact_group_id == group.id)
        )
        groups.append({**row(group), "table_bindings": [row(binding) for binding in bindings]})
    dimension_bindings = await rows(
        select(FactGroupDimensionBinding).where(FactGroupDimensionBinding.model_id == model_id)
    )
    identities = await rows(
        select(ConformedDimension).where(
            ConformedDimension.id.in_({b.conformed_dimension_id for b in dimension_bindings})
        )
    ) if dimension_bindings else []
    return snapshot_binding_shape({
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "tables": [row(table) for table in tables],
        "columns": [row(column) for column in columns],
        "dimensions": [
            row(dimension) for dimension in await rows(
                select(Dimension).where(Dimension.model_id == model_id)
            )
        ],
        "hierarchies": hierarchies,
        "fact_groups": groups,
        "conformed_dimensions": [
            {
                **row(identity),
                "bindings": [
                    row(binding) for binding in dimension_bindings
                    if binding.conformed_dimension_id == identity.id
                ],
            }
            for identity in identities
        ],
    })


@dataclass(frozen=True)
class SemanticProgramReferences:
    """Stable UUID references carried by a typed declaration.

    The schema walker validates shape only.  Model-service consumers use this
    small, pure extraction result to resolve those IDs against the authoritative
    live rows at Save and before destructive definition writes.  Keeping the
    extraction here prevents each consumer from inventing a different JSON
    reference catalogue.
    """

    model_ids: tuple[str, ...] = ()
    fact_group_ids: tuple[str, ...] = ()
    measure_ids: tuple[str, ...] = ()
    binding_ids: tuple[str, ...] = ()
    conformed_dimension_ids: tuple[str, ...] = ()


def semantic_program_references(program: Any) -> SemanticProgramReferences:
    """Extract typed UUID references without asserting that rows still exist."""
    if not isinstance(program, dict):
        return SemanticProgramReferences()

    refs: dict[str, set[str]] = {
        "model_ids": set(),
        "fact_group_ids": set(),
        "measure_ids": set(),
        "binding_ids": set(),
        "conformed_dimension_ids": set(),
    }

    def add(field: str, value: Any) -> None:
        if _is_uuid_text(value):
            refs[field].add(value)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "model_id":
                    add("model_ids", value)
                elif key == "fact_group_id":
                    add("fact_group_ids", value)
                elif key in {"measure_id", "source_measure_id"}:
                    add("measure_ids", value)
                elif key == "binding_id":
                    add("binding_ids", value)
                elif key == "conformed_dimension_id":
                    add("conformed_dimension_ids", value)
                elif key == "measure_ids" and isinstance(value, list):
                    for item in value:
                        add("measure_ids", item)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(program)
    return SemanticProgramReferences(
        **{
            field: tuple(sorted(values))
            for field, values in refs.items()
        }
    )


def _is_uuid_text(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return True


def _require_uuid(
    value: Any,
    path: str,
    scope: Any,
    issues: list[SemanticProgramSchemaIssue],
) -> bool:
    if not _is_uuid_text(value):
        issues.append(SemanticProgramSchemaIssue(
            path, "must be a UUID string", scope
        ))
        return False
    return True


def inspect_semantic_program(
    program: Any,
    *,
    path: str = "$.semantic_program",
    allow_empty_alignment: bool = False,
    allow_column_combines: bool = False,
) -> list[SemanticProgramSchemaIssue]:
    """Validate the declaration shape without resolving project-owned IDs.

    Project/model scope and measure/dimension existence are deliberately checked
    by the model service against the live database.  This walker only guarantees
    that persisted declarations are typed data, never executable SQL/Python.
    """
    issues: list[SemanticProgramSchemaIssue] = []
    if not isinstance(program, dict):
        return [SemanticProgramSchemaIssue(path, "must be an object", program)]

    kind = program.get("kind")
    valid_kind = isinstance(kind, str) and kind in SEMANTIC_PROGRAM_KINDS
    if not valid_kind:
        issues.append(SemanticProgramSchemaIssue(
            f"{path}.kind",
            f"must be one of {sorted(SEMANTIC_PROGRAM_KINDS)!r}",
            kind,
        ))
    output = program.get("output")
    if not isinstance(output, dict):
        issues.append(SemanticProgramSchemaIssue(
            f"{path}.output", "must be an object", output
        ))
        output = {}
    shape = output.get("shape")
    valid_shape = isinstance(shape, str) and shape in SEMANTIC_PROGRAM_OUTPUT_SHAPES
    if not valid_shape:
        issues.append(SemanticProgramSchemaIssue(
            f"{path}.output.shape",
            f"must be one of {sorted(SEMANTIC_PROGRAM_OUTPUT_SHAPES)!r}",
            shape,
        ))
    expected_shapes = {
        "composite_measure": {"scalar", "measure"},
        "table_program": {"row_aligned"},
    }
    if valid_kind and valid_shape and kind in expected_shapes and shape not in expected_shapes[kind]:
        issues.append(SemanticProgramSchemaIssue(
            f"{path}.output.shape",
            f"{kind!r} requires one of {sorted(expected_shapes[kind])!r}",
            shape,
        ))

    operands = program.get("operands")
    if not isinstance(operands, list) or not operands:
        issues.append(SemanticProgramSchemaIssue(
            f"{path}.operands", "must be a non-empty list", operands
        ))
        operands = []
    operand_ids: set[str] = set()
    operand_names: set[str] = set()
    operand_measure_ids: dict[str, set[str]] = {}
    declared_binding_grains: set[tuple[str, int]] = set()
    for index, operand in enumerate(operands):
        operand_path = f"{path}.operands[{index}]"
        if not isinstance(operand, dict):
            issues.append(SemanticProgramSchemaIssue(
                operand_path, "must be an object", operand
            ))
            continue
        operand_id = operand.get("id")
        if _require_uuid(operand_id, f"{operand_path}.id", operand, issues):
            if operand_id in operand_ids:
                issues.append(SemanticProgramSchemaIssue(
                    f"{operand_path}.id", "must be unique", operand_id
                ))
            operand_ids.add(operand_id)
        name = operand.get("name")
        if not isinstance(name, str) or not name.strip():
            issues.append(SemanticProgramSchemaIssue(
                f"{operand_path}.name", "must be a non-empty string", name
            ))
        else:
            normalised_name = name.strip().casefold()
            if normalised_name in operand_names:
                issues.append(SemanticProgramSchemaIssue(
                    f"{operand_path}.name", "must be unique", name
                ))
            operand_names.add(normalised_name)
        _require_uuid(operand.get("model_id"), f"{operand_path}.model_id", operand, issues)
        _require_uuid(
            operand.get("fact_group_id"),
            f"{operand_path}.fact_group_id",
            operand,
            issues,
        )
        measures = operand.get("measure_ids")
        if not isinstance(measures, list) or not measures:
            issues.append(SemanticProgramSchemaIssue(
                f"{operand_path}.measure_ids",
                "must be a non-empty list",
                measures,
            ))
            measures = []
        measure_ids: set[str] = set()
        for measure_index, measure_id in enumerate(measures):
            if _require_uuid(
                measure_id,
                f"{operand_path}.measure_ids[{measure_index}]",
                measures,
                issues,
            ):
                if measure_id in measure_ids:
                    issues.append(SemanticProgramSchemaIssue(
                        f"{operand_path}.measure_ids[{measure_index}]",
                        "must be unique per operand",
                        measure_id,
                    ))
                measure_ids.add(measure_id)
        if isinstance(operand_id, str):
            operand_measure_ids[operand_id] = measure_ids
        bindings = operand.get("dimension_bindings", [])
        # Unique within the operand: two operands of one FactGroup (two of its
        # measures side by side in a drill-across) share that group's binding.
        operand_binding_ids: set[str] = set()
        if not isinstance(bindings, list):
            issues.append(SemanticProgramSchemaIssue(
                f"{operand_path}.dimension_bindings",
                "must be a list",
                bindings,
            ))
            bindings = []
        for binding_index, binding in enumerate(bindings):
            binding_path = f"{operand_path}.dimension_bindings[{binding_index}]"
            if not isinstance(binding, dict):
                issues.append(SemanticProgramSchemaIssue(
                    binding_path, "must be an object", binding
                ))
                continue
            _require_uuid(
                binding.get("conformed_dimension_id"),
                f"{binding_path}.conformed_dimension_id",
                binding,
                issues,
            )
            binding_id = binding.get("binding_id")
            if _require_uuid(binding_id, f"{binding_path}.binding_id", binding, issues):
                if binding_id in operand_binding_ids:
                    issues.append(SemanticProgramSchemaIssue(
                        f"{binding_path}.binding_id", "must be unique", binding_id
                    ))
                operand_binding_ids.add(binding_id)
            grain_rank = binding.get("grain_rank")
            if not isinstance(grain_rank, int) or isinstance(grain_rank, bool) or grain_rank < 0:
                issues.append(SemanticProgramSchemaIssue(
                    f"{binding_path}.grain_rank",
                    "must be a non-negative integer",
                    grain_rank,
                ))
            elif _is_uuid_text(binding.get("conformed_dimension_id")):
                declared_binding_grains.add(
                    (binding["conformed_dimension_id"], grain_rank)
                )

    combine = program.get("combine")
    if valid_kind and kind in {"composite_measure", "table_program"} and combine is None:
        issues.append(SemanticProgramSchemaIssue(
            f"{path}.combine", "is required for this program kind", combine
        ))
    def inspect_expression(expression: Any, expression_path: str) -> None:
        references, expression_issues = inspect_combine_tree(
            expression,
            path=expression_path,
            reference_mode="semantic",
        )
        issues.extend(SemanticProgramSchemaIssue(i.path, i.detail, i.scope) for i in expression_issues)
        for reference in references:
            if reference.operand_id not in operand_ids:
                issues.append(SemanticProgramSchemaIssue(
                    f"{reference.path}.operand_id",
                    "must reference a declared operand",
                    reference.operand_id,
                ))
            elif reference.measure_id not in operand_measure_ids.get(reference.operand_id, set()):
                issues.append(SemanticProgramSchemaIssue(
                    f"{reference.path}.measure_id",
                    "must reference a measure declared by its operand",
                    reference.measure_id,
                ))

    if combine is not None:
        inspect_expression(combine, f"{path}.combine")

    columns = output.get("columns")
    if not isinstance(columns, list) or not columns:
        issues.append(SemanticProgramSchemaIssue(
            f"{path}.output.columns", "must be a non-empty list", columns
        ))
        columns = []
    column_names: set[str] = set()
    for index, column in enumerate(columns):
        column_path = f"{path}.output.columns[{index}]"
        if not isinstance(column, dict):
            issues.append(SemanticProgramSchemaIssue(
                column_path, "must be an object", column
            ))
            continue
        name = column.get("name")
        normalised_name = name.casefold() if isinstance(name, str) else ""
        if not isinstance(name, str) or not name.strip():
            issues.append(SemanticProgramSchemaIssue(
                f"{column_path}.name", "must be a non-empty string", name
            ))
        elif normalised_name in column_names:
            issues.append(SemanticProgramSchemaIssue(
                f"{column_path}.name", "must be unique", name
            ))
        column_names.add(normalised_name)
        data_type = column.get("data_type")
        if not isinstance(data_type, str) or not data_type.strip():
            issues.append(SemanticProgramSchemaIssue(
                f"{column_path}.data_type", "must be a non-empty string", data_type
            ))
        source = column.get("source")
        column_combine = column.get("combine")
        if column_combine is not None:
            # A further calculated column (a second composite measure in one
            # report). Only a program the router builds for one request may
            # carry it; a saved declaration keeps its single combine.
            if not allow_column_combines:
                issues.append(SemanticProgramSchemaIssue(
                    f"{column_path}.combine", "is not allowed in a saved declaration", column_combine
                ))
            elif source is not None:
                issues.append(SemanticProgramSchemaIssue(
                    f"{column_path}.combine", "requires a calculated column without a source", column_combine
                ))
            else:
                inspect_expression(column_combine, f"{column_path}.combine")
        if source is None:
            continue
        if not isinstance(source, dict):
            issues.append(SemanticProgramSchemaIssue(
                f"{column_path}.source", "must be an object or null", source
            ))
            continue
        source_operand = source.get("operand_id")
        source_measure = source.get("measure_id")
        if not isinstance(source_operand, str) or source_operand not in operand_ids:
            issues.append(SemanticProgramSchemaIssue(
                f"{column_path}.source.operand_id",
                "must reference a declared operand",
                source_operand,
            ))
        elif not isinstance(source_measure, str) or source_measure not in operand_measure_ids[source_operand]:
            issues.append(SemanticProgramSchemaIssue(
                f"{column_path}.source.measure_id",
                "must reference a measure declared by its operand",
                source_measure,
            ))

    alignment = output.get("alignment", [])
    if not isinstance(alignment, list):
        issues.append(SemanticProgramSchemaIssue(
            f"{path}.output.alignment", "must be a list", alignment
        ))
        alignment = []
    if shape == "row_aligned" and not alignment and not allow_empty_alignment:
        issues.append(SemanticProgramSchemaIssue(
            f"{path}.output.alignment",
            "must contain at least one conformed dimension for row-aligned output",
            alignment,
        ))
    alignment_dimensions: set[str] = set()
    for index, dimension in enumerate(alignment):
        dimension_path = f"{path}.output.alignment[{index}]"
        if not isinstance(dimension, dict):
            issues.append(SemanticProgramSchemaIssue(
                dimension_path, "must be an object", dimension
            ))
            continue
        dimension_id = dimension.get("conformed_dimension_id")
        if _require_uuid(dimension_id, f"{dimension_path}.conformed_dimension_id", dimension, issues):
            if dimension_id in alignment_dimensions:
                issues.append(SemanticProgramSchemaIssue(
                    f"{dimension_path}.conformed_dimension_id",
                    "must be unique",
                    dimension_id,
                ))
            alignment_dimensions.add(dimension_id)
        grain_rank = dimension.get("grain_rank")
        if not isinstance(grain_rank, int) or isinstance(grain_rank, bool) or grain_rank < 0:
            issues.append(SemanticProgramSchemaIssue(
                f"{dimension_path}.grain_rank",
                "must be a non-negative integer",
                grain_rank,
            ))
        elif _is_uuid_text(dimension_id) and (
            dimension_id,
            grain_rank,
        ) not in declared_binding_grains:
            issues.append(SemanticProgramSchemaIssue(
                dimension_path,
                "must match an explicit operand conformed binding and grain",
                dimension,
            ))
    return issues


def validate_semantic_program(program: Any, *, path: str = "$.semantic_program",
                              allow_empty_alignment: bool = False,
                              allow_column_combines: bool = False) -> None:
    # Only a transient ordinary program opts in. Published declarations retain
    # their required key and single-combine contract at every save/import/deploy boundary.
    issues = inspect_semantic_program(
        program, path=path, allow_empty_alignment=allow_empty_alignment,
        allow_column_combines=allow_column_combines,
    )
    if issues:
        first = issues[0]
        raise SemanticProgramSchemaError(first.path, first.detail)
    if program["kind"] in {"composite_measure", "table_program"}:
        from shared.recipes.numeric_expression import NumericExpressionError, validate_numeric_expression

        try:
            validate_numeric_expression(program["combine"])
        except NumericExpressionError as exc:
            raise SemanticProgramSchemaError(f"{path}.combine", str(exc)) from exc
        for index, column in enumerate(program["output"]["columns"]):
            if column.get("combine") is None:
                continue
            try:
                validate_numeric_expression(column["combine"])
            except NumericExpressionError as exc:
                raise SemanticProgramSchemaError(
                    f"{path}.output.columns[{index}].combine", str(exc)
                ) from exc
